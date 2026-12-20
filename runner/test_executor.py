"""Unit and local subprocess fixture tests for executor.py (no container launches)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import typing
import unittest
from unittest import mock

import executor
import scheduler

VALID_DIGEST = "a" * 64
VALID_IMAGE = f"docker.io/library/python@sha256:{VALID_DIGEST}"
_DEFAULT_MEM = 64 * 1024 * 1024


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        # Treat zombie processes as dead for cleanup assertions.
        state = stat.rsplit(")", 1)[1].lstrip().split(" ", 1)[0]
        return state != "Z"
    except OSError:
        return False


def _kill_pid_force(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _wait_until(predicate, timeout: float = 2.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _extract_container_name(argv: list[str]) -> str:
    return next(a.split("=", 1)[1] for a in argv if a.startswith("--name="))


class _FakePipe:
    def __init__(self, data: bytes = b"", *, block_event: threading.Event | None = None) -> None:
        self._buf = io.BytesIO(data)
        self._block_event = block_event
        self.closed = False

    def read1(self, size: int = -1) -> bytes:
        if self._block_event is not None:
            self._block_event.wait(timeout=5.0)
        return self._buf.read1(size)

    def read(self, size: int = -1) -> bytes:
        if self._block_event is not None:
            self._block_event.wait(timeout=5.0)
        return self._buf.read(size)

    def close(self) -> None:
        self.closed = True
        if self._block_event is not None:
            self._block_event.set()


class _FakeStdin:
    def __init__(self) -> None:
        self.data = bytearray()
        self.closed = False

    def write(self, chunk: bytes) -> int:
        self.data.extend(chunk)
        return len(chunk)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakePopen:
    def __init__(
        self,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        returncode: int | None = 0,
        block_event: threading.Event | None = None,
        stdin: _FakeStdin | None = None,
        sticky_none_rc: bool = False,
    ) -> None:
        self.pid = 999999
        self.stdin = stdin
        self.stdout = _FakePipe(stdout, block_event=block_event)
        self.stderr = _FakePipe(stderr)
        self._final_rc = returncode
        self._sticky_none_rc = sticky_none_rc
        self.returncode: int | None = (
            None if (block_event is not None or sticky_none_rc) else returncode
        )
        self._block_event = block_event
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        if self._sticky_none_rc:
            return None
        if self.returncode is not None:
            return self.returncode
        if self._block_event is None or self._block_event.is_set():
            self.returncode = self._final_rc if self._final_rc is not None else -9
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self._block_event is not None and not self._block_event.is_set():
            self._block_event.wait(timeout=timeout if timeout is not None else 1.0)
        if self._sticky_none_rc:
            raise subprocess.TimeoutExpired(cmd="fake-podman", timeout=timeout or 0)
        if self.returncode is None:
            self.returncode = self._final_rc if self._final_rc is not None else -9
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self._sticky_none_rc:
            self.returncode = -15
        if self._block_event is not None:
            self._block_event.set()

    def kill(self) -> None:
        self.killed = True
        if not self._sticky_none_rc:
            self.returncode = -9
        if self._block_event is not None:
            self._block_event.set()


@contextlib.contextmanager
def _patched_container(
    popen_side_effect: typing.Any,
) -> typing.Iterator[mock.MagicMock]:
    """Mock Popen, podman rm, and all OS-level signaling so dummy PIDs are never signaled."""

    def _forbid_killpg(pid: int, sig: int) -> typing.NoReturn:
        raise AssertionError(f"os.killpg unexpectedly called for mocked PID {pid} with sig {sig}")

    with (
        mock.patch("executor.subprocess.Popen", side_effect=popen_side_effect),
        mock.patch("executor.subprocess.run") as run_mock,
        mock.patch("executor.os.waitid", side_effect=ChildProcessError("mocked")),
        mock.patch("executor.os.getpgid", side_effect=ProcessLookupError("mocked")),
        mock.patch("executor.os.killpg", side_effect=_forbid_killpg),
    ):
        yield run_mock


class _WorkspaceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = pathlib.Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_host(
        self,
        command: list[str],
        *,
        cancel: threading.Event | None = None,
        broker: typing.Callable[[str], str] | None = None,
    ) -> dict[str, typing.Any]:
        return executor.execute(
            self.workspace,
            command,
            mode="host",
            image="",
            cpu=1.0,
            memory=_DEFAULT_MEM,
            cancel=cancel if cancel is not None else threading.Event(),
            broker=broker,
        )


class HostExecutionTests(_WorkspaceTestCase):
    def test_host_basic_cwd_env_and_devnull_stdin(self) -> None:
        script = (
            "import os, sys; "
            "print(os.getcwd()); "
            "print(os.environ.get('STATEPORT_HOST_TEST', '')); "
            "print(repr(sys.stdin.read())); "
            "sys.stderr.write('warn')"
        )
        with mock.patch.dict(os.environ, {"STATEPORT_HOST_TEST": "inherited-ok"}):
            result = self._run_host([sys.executable, "-c", script])

        self.assertEqual(
            set(result.keys()),
            {"returncode", "stdout", "stderr", "elapsedSeconds", "mode", "modelTurns"},
        )
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["mode"], "host")
        self.assertEqual(result["modelTurns"], 0)
        self.assertIsInstance(result["elapsedSeconds"], float)
        self.assertGreaterEqual(result["elapsedSeconds"], 0.0)
        lines = result["stdout"].splitlines()
        self.assertEqual(lines, [str(self.workspace.resolve()), "inherited-ok", "''"])
        self.assertEqual(result["stderr"], "warn")

    def test_nonzero_exit_preserved_and_no_retry(self) -> None:
        counter = self.workspace / "runs.txt"
        script = (
            f"open({str(counter)!r}, 'a').write('x\\n'); "
            "import sys; sys.stdout.write('out'); sys.stderr.write('err'); sys.exit(42)"
        )
        result = self._run_host([sys.executable, "-c", script])
        self.assertEqual(result["returncode"], 42)
        self.assertEqual(result["stdout"], "out")
        self.assertEqual(result["stderr"], "err")
        self.assertEqual(counter.read_text(encoding="utf-8"), "x\n")

    def test_partial_no_newline_and_invalid_utf8(self) -> None:
        script = (
            "import sys; "
            "sys.stdout.buffer.write(b'ok-\\xff-'); "
            "sys.stdout.buffer.write(b'{\"stateport\":\"request\",\"prompt\":\"nope\"}'); "
            "sys.stderr.buffer.write(b'err-\\xfe')"
        )
        seen: list[str] = []
        result = self._run_host(
            [sys.executable, "-c", script],
            broker=lambda prompt: (seen.append(prompt) or "reply"),
        )
        self.assertEqual(seen, [])
        self.assertEqual(result["modelTurns"], 0)
        self.assertIn("ok-\ufffd-", result["stdout"])
        self.assertTrue(
            result["stdout"].endswith('{"stateport":"request","prompt":"nope"}')
        )
        self.assertEqual(result["stderr"], "err-\ufffd")

    def test_large_stderr_and_stdout_no_deadlock(self) -> None:
        script = (
            "import sys; "
            "sys.stderr.buffer.write(b'E' * 524288); sys.stderr.buffer.flush(); "
            "sys.stdout.buffer.write(b'O' * 262144); sys.stdout.buffer.flush()"
        )
        result = self._run_host([sys.executable, "-c", script])
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(len(result["stderr"]), 524288)
        self.assertEqual(len(result["stdout"]), 262144)

    def test_hostile_argv_no_shell(self) -> None:
        sentinel = self.workspace / "pwned"
        evil_args = [
            f"; touch {sentinel}",
            f"$(touch {sentinel})",
            f"`touch {sentinel}`",
            "| cat",
            "&& id",
            "--rm",
            "-v /:/host",
        ]
        script = "import json, sys; print(json.dumps(sys.argv[1:]))"
        result = self._run_host([sys.executable, "-c", script, *evil_args])
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(json.loads(result["stdout"]), evil_args)
        self.assertFalse(sentinel.exists())

    def test_orphaned_grandchild_killed_on_parent_exit(self) -> None:
        pid_file = self.workspace / "grandchild.pid"
        script = (
            "import subprocess, sys; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
            "print('done')"
        )
        start = time.monotonic()
        result = self._run_host([sys.executable, "-c", script])
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 5.0)
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stdout"], "done\n")
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_until(lambda: not _pid_alive(grandchild_pid)))

    def test_very_fast_child_exit_while_draining(self) -> None:
        script = (
            "import os; "
            "os.write(1, b'O' * 262144); "
            "os.write(2, b'E' * 262144); "
            "os._exit(7)"
        )
        for i in range(10):
            with self.subTest(iteration=i):
                start = time.monotonic()
                result = self._run_host([sys.executable, "-c", script])
                self.assertLess(time.monotonic() - start, 5.0)
                self.assertEqual(result["returncode"], 7)
                self.assertEqual(result["stdout"], "O" * 262144)
                self.assertEqual(result["stderr"], "E" * 262144)

    def test_surviving_pipe_inheritor_does_not_hang_close(self) -> None:
        pid_file = self.workspace / "inheritor.pid"
        script = (
            "import subprocess, sys; "
            "p = subprocess.Popen("
            "[sys.executable, '-c', 'import time; time.sleep(30)'], "
            "start_new_session=True, "
            "stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr, "
            "close_fds=False"
            "); "
            f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
            "sys.stdout.write('parent-done\\n'); sys.stdout.flush()"
        )
        inheritor_pid: int | None = None
        try:
            start = time.monotonic()
            result = self._run_host(
                [sys.executable, "-c", script],
                broker=lambda _p: "unused",
            )
            elapsed = time.monotonic() - start
            inheritor_pid = int(pid_file.read_text(encoding="utf-8").strip())
            self.assertLess(elapsed, 4.0)
            self.assertEqual(result["returncode"], 0)
            self.assertEqual(result["stdout"], "parent-done\n")
            self.assertEqual(result["modelTurns"], 0)
        finally:
            if inheritor_pid is not None:
                _kill_pid_force(inheritor_pid)

    def test_surviving_chatty_pipe_inheritor_bounded_by_grace(self) -> None:
        pid_file = self.workspace / "chatty.pid"
        script = (
            "import subprocess, sys; "
            "child = 'import sys, time\\n"
            "while True:\\n"
            " sys.stdout.write(\"tick\\\\n\"); sys.stdout.flush()\\n"
            " time.sleep(0.01)\\n'; "
            "p = subprocess.Popen("
            "[sys.executable, '-c', child], "
            "start_new_session=True, "
            "stdout=sys.stdout, stderr=sys.stderr, "
            "close_fds=False"
            "); "
            f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
            "sys.stdout.write('parent-exited\\n'); sys.stdout.flush()"
        )
        inheritor_pid: int | None = None
        try:
            start = time.monotonic()
            with (
                mock.patch.object(executor, "_POST_EXIT_DRAIN_SECONDS", 0.2),
                mock.patch.object(executor, "_POST_EXIT_GRACE_SECONDS", 0.1),
            ):
                result = self._run_host([sys.executable, "-c", script])
            elapsed = time.monotonic() - start
            inheritor_pid = int(pid_file.read_text(encoding="utf-8").strip())
            self.assertLess(elapsed, 2.0)
            self.assertEqual(result["returncode"], 0)
            self.assertIn("parent-exited\n", result["stdout"])
        finally:
            if inheritor_pid is not None:
                _kill_pid_force(inheritor_pid)


class BrokerTests(_WorkspaceTestCase):
    def test_broker_multiturn_filtering_unicode_and_large_stderr(self) -> None:
        script = (
            "import json, sys, time; "
            "sys.stdout.write('before\\n'); sys.stdout.flush(); "
            "sys.stderr.buffer.write(b'S' * 400000); sys.stderr.buffer.flush(); "
            # Split request line across two writes
            "sys.stdout.write('{\"stateport\":\"req'); sys.stdout.flush(); "
            "time.sleep(0.05); "
            "sys.stdout.write('uest\",\"prompt\":\"héllo\\\\n1\"}\\n'); sys.stdout.flush(); "
            "r1 = json.loads(sys.stdin.readline()); "
            "assert r1 == {'stateport': 'response', 'text': 'ans-1\\né'}, r1; "
            # Non-matching JSON lines must pass through untouched
            "sys.stdout.write('{\"stateport\":\"request\",\"prompt\":\"x\",\"extra\":1}\\n'); "
            "sys.stdout.write('{\"stateport\":\"request\",\"prompt\":123}\\n'); "
            "sys.stdout.write('{\"stateport\":\"other\",\"prompt\":\"x\"}\\n'); "
            "sys.stdout.buffer.write(b'{\"stateport\":\"request\",\"prompt\":\"\\xff\"}\\n'); "
            # Second valid request with reversed key order
            "sys.stdout.write('{\"prompt\":\"two\",\"stateport\":\"request\"}\\n'); sys.stdout.flush(); "
            "r2 = json.loads(sys.stdin.readline()); "
            "assert r2 == {'stateport': 'response', 'text': 'ans-2'}, r2; "
            "sys.stdout.write('after-no-nl'); sys.stdout.flush()"
        )
        prompts: list[str] = []

        def broker(prompt: str) -> str:
            prompts.append(prompt)
            return "ans-1\né" if len(prompts) == 1 else "ans-2"

        result = self._run_host([sys.executable, "-c", script], broker=broker)
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["modelTurns"], 2)
        self.assertEqual(prompts, ["héllo\n1", "two"])
        self.assertEqual(len(result["stderr"]), 400000)
        self.assertNotIn('"héllo', result["stdout"])
        self.assertNotIn('"prompt":"two"', result["stdout"])
        self.assertNotIn("ans-1", result["stdout"])
        self.assertIn("before\n", result["stdout"])
        self.assertIn('{"stateport":"request","prompt":"x","extra":1}\n', result["stdout"])
        self.assertIn('{"stateport":"request","prompt":123}\n', result["stdout"])
        self.assertIn('{"stateport":"other","prompt":"x"}\n', result["stdout"])
        self.assertIn("\ufffd", result["stdout"])
        self.assertTrue(result["stdout"].endswith("after-no-nl"))

    def test_malformed_duplicate_protocol_keys_pass_through(self) -> None:
        deep_json = ('{"a":' * 1200) + "1" + ("}" * 1200) + "\n"
        malformed_lines = [
            '{"stateport":"request","prompt":"a","prompt":"b"}\n',
            '{"stateport":"request","stateport":"request","prompt":"a"}\n',
            '{"stateport":"other","stateport":"request","prompt":"a"}\n',
            '{"stateport":"request","prompt":"a","\\u0070rompt":"b"}\n',
            '{"stateport":"request","prompt":NaN}\n',
            '{"stateport":"request","prompt":Infinity}\n',
            '{"stateport":"request","prompt":-Infinity}\n',
            '{"stateport":"request","prompt":"\\ud800"}\n',
            ' {"stateport":"request","prompt":"leading-space"}\n',
            '{"stateport":"request","prompt":"trailing"} \n',
            deep_json,
        ]
        payload = "".join(malformed_lines).encode("ascii") + (
            b'{"stateport":"request","prompt":"valid"}\n'
        )
        script = (
            "import json, sys; "
            f"sys.stdout.buffer.write({payload!r}); sys.stdout.flush(); "
            "resp = json.loads(sys.stdin.readline()); "
            "assert resp == {'stateport': 'response', 'text': 'ok'}, resp"
        )
        seen: list[str] = []
        result = self._run_host(
            [sys.executable, "-c", script],
            broker=lambda prompt: (seen.append(prompt) or "ok"),
        )
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(seen, ["valid"])
        self.assertEqual(result["modelTurns"], 1)
        for line in malformed_lines:
            self.assertIn(line, result["stdout"])
        self.assertNotIn('"prompt":"valid"', result["stdout"])

    def test_broker_exception_cleans_up_child(self) -> None:
        pid_file = self.workspace / "child.pid"
        script = (
            "import os, sys, time; "
            f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
            "sys.stdout.write('{\"stateport\":\"request\",\"prompt\":\"boom\"}\\n'); "
            "sys.stdout.flush(); "
            "sys.stdin.readline(); "
            "time.sleep(30)"
        )

        def failing_broker(_prompt: str) -> str:
            raise RuntimeError("broker failed")

        with self.assertRaisesRegex(RuntimeError, "broker failed"):
            self._run_host([sys.executable, "-c", script], broker=failing_broker)

        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_until(lambda: not _pid_alive(child_pid)))

    def test_broker_child_exits_without_reading_response(self) -> None:
        script = (
            "import sys; "
            "sys.stdout.write('{\"stateport\":\"request\",\"prompt\":\"bye\"}\\n'); "
            "sys.stdout.flush(); "
            "sys.stdout.write('tail\\n'); sys.stdout.flush()"
        )
        result = self._run_host(
            [sys.executable, "-c", script],
            broker=lambda _prompt: "late-response",
        )
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["modelTurns"], 1)
        self.assertEqual(result["stdout"], "tail\n")

    def test_broker_large_reply_to_fast_exiting_child_does_not_hang(self) -> None:
        script = (
            "import os; "
            "os.write(1, b'{\"stateport\":\"request\",\"prompt\":\"bye-big\"}\\n' + b'T' * 131072); "
            "os._exit(0)"
        )
        start = time.monotonic()
        result = self._run_host(
            [sys.executable, "-c", script],
            broker=lambda _prompt: "R" * (512 * 1024),
        )
        self.assertLess(time.monotonic() - start, 5.0)
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["modelTurns"], 1)
        self.assertEqual(result["stdout"], "T" * 131072)

    def test_broker_cancel_inside_callback(self) -> None:
        cancel = threading.Event()
        pid_file = self.workspace / "child.pid"
        script = (
            "import os, sys; "
            f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
            "sys.stdout.write('{\"stateport\":\"request\",\"prompt\":\"hi\"}\\n'); "
            "sys.stdout.flush(); "
            "data = sys.stdin.readline(); "
            "print('GOT:' + data)"
        )

        def cancelling_broker(_prompt: str) -> str:
            cancel.set()
            return "should-not-be-sent"

        with self.assertRaises(executor.ExecutionCancelled):
            self._run_host(
                [sys.executable, "-c", script],
                cancel=cancel,
                broker=cancelling_broker,
            )

        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_until(lambda: not _pid_alive(child_pid)))


class CancellationTests(_WorkspaceTestCase):
    def test_cancel_before_start_does_not_spawn(self) -> None:
        cancel = threading.Event()
        cancel.set()
        with mock.patch("executor.subprocess.Popen") as popen_mock:
            with self.assertRaises(executor.ExecutionCancelled):
                self._run_host(["echo", "never"], cancel=cancel)
        popen_mock.assert_not_called()

    def test_cancel_kills_process_group_and_grandchild(self) -> None:
        pids_file = self.workspace / "pids.json"
        script = (
            "import json, os, subprocess, sys, time; "
            "g = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)']); "
            f"open({str(pids_file)!r}, 'w').write(json.dumps([os.getpid(), g.pid])); "
            "time.sleep(30)"
        )
        cancel = threading.Event()

        def trigger() -> None:
            _wait_until(pids_file.exists, timeout=2.0)
            time.sleep(0.05)
            cancel.set()

        timer = threading.Thread(target=trigger, daemon=True)
        timer.start()
        start = time.monotonic()
        with self.assertRaises(executor.ExecutionCancelled):
            self._run_host([sys.executable, "-c", script], cancel=cancel)
        elapsed = time.monotonic() - start
        timer.join(timeout=1.0)
        self.assertLess(elapsed, 5.0)
        parent_pid, grandchild_pid = json.loads(pids_file.read_text(encoding="utf-8"))
        self.assertTrue(_wait_until(lambda: not _pid_alive(parent_pid)))
        self.assertTrue(_wait_until(lambda: not _pid_alive(grandchild_pid)))

    def test_cancel_during_blocked_read_with_broker(self) -> None:
        cancel = threading.Event()
        pid_file = self.workspace / "child.pid"
        script = (
            "import os, time; "
            f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
            "time.sleep(30)"
        )

        def trigger() -> None:
            _wait_until(pid_file.exists, timeout=2.0)
            cancel.set()

        timer = threading.Thread(target=trigger, daemon=True)
        timer.start()
        start = time.monotonic()
        with self.assertRaises(executor.ExecutionCancelled):
            self._run_host(
                [sys.executable, "-c", script],
                cancel=cancel,
                broker=lambda _p: "unused",
            )
        timer.join(timeout=1.0)
        self.assertLess(time.monotonic() - start, 4.0)
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_until(lambda: not _pid_alive(child_pid)))

    def test_cancel_during_large_blocked_broker_reply(self) -> None:
        cancel = threading.Event()
        broker_returned = threading.Event()
        pid_file = self.workspace / "child.pid"
        # Child sends a request and never reads stdin, filling the pipe buffer.
        script = (
            "import os, sys, time; "
            f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
            "sys.stdout.write('{\"stateport\":\"request\",\"prompt\":\"big\"}\\n'); "
            "sys.stdout.flush(); "
            "time.sleep(30)"
        )
        calls: list[str] = []

        def big_broker(prompt: str) -> str:
            calls.append(prompt)
            broker_returned.set()
            return "X" * (1024 * 1024)

        def trigger() -> None:
            self.assertTrue(broker_returned.wait(timeout=2.0))
            time.sleep(0.05)
            cancel.set()

        timer = threading.Thread(target=trigger, daemon=True)
        timer.start()
        start = time.monotonic()
        with self.assertRaises(executor.ExecutionCancelled):
            self._run_host(
                [sys.executable, "-c", script],
                cancel=cancel,
                broker=big_broker,
            )
        elapsed = time.monotonic() - start
        timer.join(timeout=1.0)
        self.assertEqual(calls, ["big"])
        self.assertLess(elapsed, 4.0)
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(_wait_until(lambda: not _pid_alive(child_pid)))


class MockedContainerTests(_WorkspaceTestCase):
    def _run_container(
        self,
        command: list[str],
        *,
        image: str = VALID_IMAGE,
        cpu: float = 1.0,
        memory: int = 1024,
        cancel: threading.Event | None = None,
        broker: typing.Callable[[str], str] | None = None,
        network: str = "none",
    ) -> dict[str, typing.Any]:
        return executor.execute(
            self.workspace,
            command,
            mode="container",
            image=image,
            cpu=cpu,
            memory=memory,
            cancel=cancel if cancel is not None else threading.Event(),
            broker=broker,
            network=network,
        )

    def test_container_flags_env_isolation_and_unique_names(self) -> None:
        calls: list[tuple[list[str], dict[str, typing.Any]]] = []

        def fake_popen(argv: list[str], **kwargs: typing.Any) -> _FakePopen:
            calls.append((list(argv), kwargs))
            return _FakePopen(stdout=b"container-ok\n", stderr=b"")

        with (
            mock.patch.dict(os.environ, {"STATEPORT_TEST_SECRET": "top-secret-value"}),
            _patched_container(fake_popen) as run_mock,
        ):
            r1 = self._run_container(
                ["python3", "--privileged", "--volume=/:/host", "; id"],
                cpu=1.5,
                memory=268435456,
            )
            r2 = self._run_container(
                ["echo", "hi"],
                image=f"sha256:{'b' * 64}",
                cpu=0.0001,
                network="slirp4netns",
            )

        run_mock.assert_not_called()
        self.assertEqual(r1["mode"], "container")
        self.assertEqual(r1["stdout"], "container-ok\n")
        self.assertEqual(r1["returncode"], 0)
        self.assertEqual(r2["returncode"], 0)

        argv1, kw1 = calls[0]
        argv2, _kw2 = calls[1]
        self.assertFalse(kw1["shell"])
        self.assertTrue(kw1["start_new_session"])
        self.assertEqual(kw1["stdin"], subprocess.DEVNULL)
        self.assertIsNone(kw1["cwd"])
        self.assertNotIn("STATEPORT_TEST_SECRET", kw1["env"])
        self.assertNotIn("--env-host", argv1)
        self.assertEqual(argv1[:5], ["podman", "run", "--rm", "--pull=never", "--interactive"])

        name1 = _extract_container_name(argv1)
        name2 = _extract_container_name(argv2)
        self.assertNotEqual(name1, name2)
        self.assertTrue(name1.startswith("stateport-worker-"))

        expected_flags = [
            "--label=io.stateport.role=worker",
            "--read-only",
            "--tmpfs=/tmp:rw,nosuid,nodev",
            "--security-opt=no-new-privileges",
            "--cap-drop=ALL",
            "--userns=keep-id",
            f"--user={os.getuid()}:{os.getgid()}",
            "--env=HOME=/tmp",
            "--network=none",
            f"--volume={self.workspace.resolve()}:/work:rw",
            "--workdir=/work",
            "--cpus=1.5",
            "--memory=268435456b",
        ]
        for flag in expected_flags:
            self.assertIn(flag, argv1)

        img_idx = argv1.index(VALID_IMAGE)
        podman_opts = argv1[:img_idx]
        volume_flags = [a for a in podman_opts if a.startswith("--volume=") or a in ("-v", "--mount")]
        self.assertEqual(volume_flags, [f"--volume={self.workspace.resolve()}:/work:rw"])
        self.assertEqual(
            argv1[img_idx + 1 :],
            ["python3", "--privileged", "--volume=/:/host", "; id"],
        )

        self.assertIn("--network=slirp4netns", argv2)
        self.assertIn("--cpus=0.0001", argv2)
        self.assertIn("--memory=1024b", argv2)

    def test_valid_image_variants(self) -> None:
        valid_images = [
            VALID_IMAGE,
            f"localhost:5000/org/worker_1.0@sha256:{'c' * 64}",
            f"python@sha256:{'d' * 64}",
            f"sha256:{'e' * 64}",
            "f" * 64,
        ]
        for img in valid_images:
            with _patched_container(lambda _argv, **_kw: _FakePopen()):
                res = self._run_container(["true"], image=img, cpu=2.0, memory=4096)
            self.assertEqual(res["returncode"], 0)

    def test_rejects_invalid_images_and_options(self) -> None:
        bad_images = [
            "",
            "--privileged",
            "-v",
            f"-docker.io/library/python@sha256:{VALID_DIGEST}",
            "python:latest",
            "docker.io/library/python",
            f"docker.io/library/python:3.12@sha256:{VALID_DIGEST}",
            "docker.io/library/python@sha256:1234",
            f"docker.io/library/python@sha256:{'A' * 64}",
            f"docker.io/library/python@sha512:{'a' * 128}",
            f"docker.io/library/python@sha256:{VALID_DIGEST} --privileged",
            f"docker.io/library/python@sha256:{VALID_DIGEST}\n",
            f"registry.local:99999/img@sha256:{VALID_DIGEST}",
            f"docker.io/../python@sha256:{VALID_DIGEST}",
        ]
        for img in bad_images:
            with self.subTest(image=img):
                with self.assertRaises(ValueError):
                    self._run_container(["true"], image=img)

    def test_rejects_unsafe_workspace_and_arguments(self) -> None:
        root_link = self.workspace / "to_root"
        root_link.symlink_to("/")
        colon_dir = self.workspace / "a:b"
        colon_dir.mkdir()
        comma_dir = self.workspace / "a,b"
        comma_dir.mkdir()
        file_path = self.workspace / "file.txt"
        file_path.write_text("hi", encoding="utf-8")

        for bad_ws in (pathlib.Path("/"), root_link, colon_dir, comma_dir, file_path):
            with self.subTest(ws=str(bad_ws)):
                with self.assertRaises(ValueError):
                    executor.execute(
                        bad_ws,
                        ["true"],
                        mode="container",
                        image=VALID_IMAGE,
                        cpu=1.0,
                        memory=1024,
                        cancel=threading.Event(),
                    )

        for bad_net in ("host", "--network=host", "slirp4netns:allow_host_loopback=true"):
            with self.subTest(network=bad_net):
                with self.assertRaises(ValueError):
                    self._run_container(["true"], network=bad_net)

        for bad_cpu, bad_mem in (
            (0, 1024),
            (-1, 1024),
            (float("nan"), 1024),
            (True, 1024),
            (1.0, 0),
            (1.0, False),
        ):
            with self.subTest(cpu=bad_cpu, mem=bad_mem):
                with self.assertRaises(ValueError):
                    self._run_container(
                        ["true"],
                        cpu=bad_cpu,  # type: ignore[arg-type]
                        memory=bad_mem,  # type: ignore[arg-type]
                    )

        for bad_cmd in ([], ["", "arg"], ["echo", "a\x00b"], "echo hi"):
            with self.subTest(cmd=bad_cmd):
                with self.assertRaises((ValueError, TypeError)):
                    self._run_container(bad_cmd)  # type: ignore[arg-type]

    def test_container_cancel_removes_only_own_container(self) -> None:
        block = threading.Event()
        cancel = threading.Event()
        captured_name: list[str] = []

        def fake_popen(argv: list[str], **_kwargs: typing.Any) -> _FakePopen:
            captured_name.append(_extract_container_name(argv))
            return _FakePopen(block_event=block)

        def trigger() -> None:
            _wait_until(lambda: bool(captured_name), timeout=2.0)
            cancel.set()

        timer = threading.Thread(target=trigger, daemon=True)
        timer.start()
        with _patched_container(fake_popen) as run_mock:
            with self.assertRaises(executor.ExecutionCancelled):
                self._run_container(["sleep", "30"], cancel=cancel)
        timer.join(timeout=1.0)
        run_mock.assert_called_once()
        rm_argv = run_mock.call_args.args[0]
        self.assertEqual(rm_argv, ["podman", "rm", "--force", "--ignore", captured_name[0]])

    def test_container_late_client_error_cleanup(self) -> None:
        cases = [
            (125, False, True, 125),
            (-15, False, True, -15),
            (None, True, True, -1),
            (0, False, False, 0),
            (42, False, False, 42),
        ]
        for rc, sticky_none, expect_rm, expected_out_rc in cases:
            with self.subTest(returncode=rc):
                captured_name: list[str] = []
                fake_stdin = _FakeStdin()

                def fake_popen(argv: list[str], **_kwargs: typing.Any) -> _FakePopen:
                    captured_name.append(_extract_container_name(argv))
                    return _FakePopen(
                        stdout=b'{"stateport":"request","prompt":"ping"}\npartial-out\n',
                        stderr=b"engine-msg\n",
                        returncode=rc,
                        stdin=fake_stdin,
                        sticky_none_rc=sticky_none,
                    )

                waitid_cm = (
                    mock.patch("executor.os.waitid", return_value=object())
                    if sticky_none
                    else contextlib.nullcontext()
                )
                wait_timeout_cm = (
                    mock.patch.object(executor, "_WAIT_TIMEOUT_SECONDS", 0.05)
                    if sticky_none
                    else contextlib.nullcontext()
                )
                with _patched_container(fake_popen) as run_mock, waitid_cm, wait_timeout_cm:
                    res = self._run_container(["agent"], broker=lambda _p: "pong")

                self.assertEqual(res["returncode"], expected_out_rc)
                self.assertEqual(res["stdout"], "partial-out\n")
                self.assertEqual(res["stderr"], "engine-msg\n")
                self.assertEqual(res["modelTurns"], 1)
                if expect_rm:
                    run_mock.assert_called_once()
                    self.assertEqual(
                        run_mock.call_args.args[0],
                        ["podman", "rm", "--force", "--ignore", captured_name[0]],
                    )
                else:
                    run_mock.assert_not_called()

    def test_container_broker_exception_and_bad_return_remove_container(self) -> None:
        for broker_fn, expected_exc in (
            (lambda _p: (_ for _ in ()).throw(RuntimeError("boom")), RuntimeError),
            (lambda _p: 123, TypeError),  # type: ignore[return-value]
            (lambda _p: (_ for _ in ()).throw(KeyboardInterrupt()), KeyboardInterrupt),
        ):
            with self.subTest(exc=expected_exc.__name__):
                captured_name: list[str] = []
                fake_stdin = _FakeStdin()

                def fake_popen(argv: list[str], **kwargs: typing.Any) -> _FakePopen:
                    self.assertEqual(kwargs["stdin"], subprocess.PIPE)
                    captured_name.append(_extract_container_name(argv))
                    return _FakePopen(
                        stdout=b'{"stateport":"request","prompt":"hi"}\n',
                        stdin=fake_stdin,
                    )

                with _patched_container(fake_popen) as run_mock:
                    with self.assertRaises(expected_exc):
                        self._run_container(["agent"], broker=broker_fn)

                run_mock.assert_called_once()
                self.assertEqual(
                    run_mock.call_args.args[0],
                    ["podman", "rm", "--force", "--ignore", captured_name[0]],
                )


_FAKE_PODMAN_SCRIPT = """#!{python}
import json, os, pathlib, signal, subprocess, sys, time

state_dir = pathlib.Path(os.environ["XDG_DATA_HOME"]) / "fake-podman"
containers_dir = state_dir / "containers"
calls_file = state_dir / "calls.jsonl"
behavior_file = state_dir / "behavior.json"
containers_dir.mkdir(parents=True, exist_ok=True)
behavior = json.loads(behavior_file.read_text(encoding="utf-8")) if behavior_file.exists() else {{}}

def log(entry):
    with calls_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")

argv = sys.argv[1:]
if argv[:1] == ["rm"]:
    name = argv[-1]
    log({{"cmd": "rm", "argv": argv, "envKeys": sorted(os.environ.keys())}})
    (containers_dir / name).unlink(missing_ok=True)
    sys.exit(0)

if argv[:1] == ["run"]:
    name = next(a.split("=", 1)[1] for a in argv if a.startswith("--name="))
    log({{"cmd": "run", "name": name, "argv": argv, "envKeys": sorted(os.environ.keys()), "pid": os.getpid()}})
    container_file = containers_dir / name
    container_file.write_text(json.dumps({{"pid": os.getpid(), "argv": argv}}), encoding="utf-8")

    mode = behavior.get("mode", "ok")
    if mode == "exit_code":
        rc = int(behavior.get("returncode", 125))
        err_msg = behavior.get("stderr", "")
        out_msg = behavior.get("stdout", "")
        if out_msg:
            sys.stdout.write(out_msg)
            sys.stdout.flush()
        if err_msg:
            sys.stderr.write(err_msg)
            sys.stderr.flush()
        if rc not in (125,) and "--rm" in argv and not behavior.get("keepOnExit"):
            container_file.unlink(missing_ok=True)
        sys.exit(rc)

    if mode == "sigkill_self":
        if behavior.get("pidFile"):
            pathlib.Path(behavior["pidFile"]).write_text(str(os.getpid()), encoding="utf-8")
        sys.stdout.write("ready\\n")
        sys.stdout.flush()
        time.sleep(30)

    if mode == "blocked_pipes_ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        g = subprocess.Popen(
            [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"],
            stdout=sys.stdout,
            stderr=sys.stderr,
            close_fds=False,
        )
        pids_file = pathlib.Path(behavior["pidsFile"])
        pids_file.write_text(json.dumps([os.getpid(), g.pid]), encoding="utf-8")
        sys.stdout.write('{{"stateport":"request","prompt":"hold"}}\\n')
        sys.stdout.flush()
        # Fill stdout and stderr pipe buffers while ignoring stdin completely.
        os.write(1, b"O" * 262144)
        os.write(2, b"E" * 262144)
        time.sleep(30)

    if mode == "broker_multiturn":
        sys.stdout.write('{{"stateport":"request","prompt":"one"}}\\n')
        sys.stdout.flush()
        r1 = json.loads(sys.stdin.readline())
        assert r1 == {{"stateport": "response", "text": "reply-1"}}, r1
        sys.stdout.write('{{"stateport":"request","prompt":"two"}}\\n')
        sys.stdout.flush()
        r2 = json.loads(sys.stdin.readline())
        assert r2 == {{"stateport": "response", "text": "reply-2"}}, r2
        sys.stdout.write("done\\n")
        sys.stdout.flush()
        if "--rm" in argv:
            container_file.unlink(missing_ok=True)
        sys.exit(0)

    if "--rm" in argv:
        container_file.unlink(missing_ok=True)
    sys.stdout.write("fake-podman-ok\\n")
    sys.stdout.flush()
    sys.exit(0)

sys.stderr.write(f"unexpected podman argv: {{argv!r}}\\n")
sys.exit(2)
"""


def _git(cwd: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(cwd),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        },
    )
    return proc.stdout


def _make_git_repo_with_hidden_worktrees(base: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    repo = base / "main-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "note.txt").write_text("main-original\n", encoding="utf-8")
    _git(repo, "add", "note.txt")
    _git(repo, "commit", "-m", "initial")

    hidden_root = base / ".hidden-worktrees"
    hidden_root.mkdir()
    wt1 = hidden_root / "wt-1"
    wt2 = hidden_root / "wt-2"
    _git(repo, "worktree", "add", "-b", "branch-1", str(wt1))
    _git(repo, "worktree", "add", "-b", "branch-2", str(wt2))
    return repo, wt1, wt2


class FakePodmanProcessControlTests(_WorkspaceTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bin_dir = self.workspace / "bin"
        self.bin_dir.mkdir()
        self.data_home = self.workspace / "xdg-data"
        self.state_dir = self.data_home / "fake-podman"
        self.containers_dir = self.state_dir / "containers"
        self.containers_dir.mkdir(parents=True)
        self.podman_path = self.bin_dir / "podman"
        self.podman_path.write_text(_FAKE_PODMAN_SCRIPT.format(python=sys.executable), encoding="utf-8")
        self.podman_path.chmod(self.podman_path.stat().st_mode | stat.S_IXUSR)
        self.work_dir = self.workspace / "work"
        self.work_dir.mkdir()

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.workspace),
            "XDG_DATA_HOME": str(self.data_home),
        }
        if extra:
            env.update(extra)
        return env

    def _set_behavior(self, data: dict[str, typing.Any]) -> None:
        (self.state_dir / "behavior.json").write_text(json.dumps(data), encoding="utf-8")

    def _read_calls(self) -> list[dict[str, typing.Any]]:
        calls_file = self.state_dir / "calls.jsonl"
        if not calls_file.exists():
            return []
        return [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _active_containers(self) -> list[str]:
        return sorted(p.name for p in self.containers_dir.iterdir() if p.is_file())

    def test_missing_podman_raises_without_host_fallback(self) -> None:
        empty_bin = self.workspace / "empty-bin"
        empty_bin.mkdir()
        sentinel = self.work_dir / "must-not-run-on-host"
        with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}, clear=True):
            with self.assertRaises(FileNotFoundError):
                executor.execute(
                    self.work_dir,
                    [sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('bad')"],
                    mode="container",
                    image=VALID_IMAGE,
                    cpu=0.5,
                    memory=64 * 1024 * 1024,
                    cancel=threading.Event(),
                )
        self.assertFalse(sentinel.exists())
        self.assertEqual(self._read_calls(), [])
        self.assertEqual(self._active_containers(), [])

    def test_missing_host_command_raises_cleanly(self) -> None:
        missing = self.work_dir / "no-such-binary-stateport"
        with self.assertRaises(FileNotFoundError):
            self._run_host([str(missing)])

    def test_operator_command_edits_workspace_and_preserves_exit(self) -> None:
        target = self.work_dir / "edited.txt"
        script = (
            f"open({str(target)!r}, 'w').write('operator-edit\\n'); "
            "import sys; sys.stdout.write('edited'); sys.exit(17)"
        )
        res = executor.execute(
            self.work_dir,
            [sys.executable, "-c", script],
            mode="host",
            image="",
            cpu=0.5,
            memory=64 * 1024 * 1024,
            cancel=threading.Event(),
        )
        self.assertEqual(res["mode"], "host")
        self.assertEqual(res["returncode"], 17)
        self.assertEqual(res["stdout"], "edited")
        self.assertEqual(target.read_text(encoding="utf-8"), "operator-edit\n")

    def test_partial_core_and_memory_flags_in_container_argv(self) -> None:
        cases = [
            (0.25, 32 * 1024 * 1024, "--cpus=0.25", f"--memory={32 * 1024 * 1024}b"),
            (0.5, 64 * 1024 * 1024, "--cpus=0.5", f"--memory={64 * 1024 * 1024}b"),
            (1.5, 192 * 1024 * 1024, "--cpus=1.5", f"--memory={192 * 1024 * 1024}b"),
            (2.0, 256 * 1024 * 1024, "--cpus=2", f"--memory={256 * 1024 * 1024}b"),
            (10.0, 512 * 1024 * 1024, "--cpus=10", f"--memory={512 * 1024 * 1024}b"),
        ]
        with mock.patch.dict(os.environ, self._env(), clear=True):
            for cpu, mem, expected_cpu, expected_mem in cases:
                with self.subTest(cpu=cpu, mem=mem):
                    self._set_behavior({"mode": "ok"})
                    res = executor.execute(
                        self.work_dir,
                        ["echo", "ok"],
                        mode="container",
                        image=VALID_IMAGE,
                        cpu=cpu,
                        memory=mem,
                        cancel=threading.Event(),
                    )
                    self.assertEqual(res["returncode"], 0)
                    self.assertEqual(res["mode"], "container")
                    last_call = self._read_calls()[-1]
                    self.assertEqual(last_call["cmd"], "run")
                    self.assertIn(expected_cpu, last_call["argv"])
                    self.assertIn(expected_mem, last_call["argv"])
        self.assertEqual(self._active_containers(), [])

    def test_fake_podman_normal_nonzero_engine_error_and_sigkill_zero_idle_containers(self) -> None:
        with mock.patch.dict(os.environ, self._env(), clear=True):
            self._set_behavior({"mode": "exit_code", "returncode": 0, "stdout": "ok\n"})
            r0 = executor.execute(
                self.work_dir, ["true"], mode="container", image=VALID_IMAGE,
                cpu=0.5, memory=64 * 1024 * 1024, cancel=threading.Event(),
            )
            self.assertEqual((r0["returncode"], r0["stdout"], r0["mode"]), (0, "ok\n", "container"))
            self.assertEqual(self._active_containers(), [])
            self.assertEqual([c["cmd"] for c in self._read_calls()], ["run"])

            self._set_behavior({"mode": "exit_code", "returncode": 42, "stderr": "app-fail\n"})
            r42 = executor.execute(
                self.work_dir, ["false"], mode="container", image=VALID_IMAGE,
                cpu=0.5, memory=64 * 1024 * 1024, cancel=threading.Event(),
            )
            self.assertEqual((r42["returncode"], r42["stderr"], r42["mode"]), (42, "app-fail\n", "container"))
            self.assertEqual(self._active_containers(), [])
            self.assertEqual([c["cmd"] for c in self._read_calls()], ["run", "run"])

            # Engine error (125) must clean up its own container and never fall back to host.
            sentinel = self.work_dir / "host-fallback-sentinel"
            self._set_behavior({"mode": "exit_code", "returncode": 125, "stderr": "image not found\n"})
            r125 = executor.execute(
                self.work_dir,
                [sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('bad')"],
                mode="container", image=VALID_IMAGE,
                cpu=0.5, memory=64 * 1024 * 1024, cancel=threading.Event(),
            )
            self.assertFalse(sentinel.exists())
            self.assertEqual((r125["returncode"], r125["stderr"], r125["mode"]), (125, "image not found\n", "container"))
            self.assertEqual(self._active_containers(), [])
            calls = self._read_calls()
            self.assertEqual([c["cmd"] for c in calls], ["run", "run", "run", "rm"])
            self.assertEqual(calls[-1]["argv"], ["rm", "--force", "--ignore", calls[-2]["name"]])

            # External SIGKILL of the podman client also triggers rm and leaves zero idle containers.
            pid_file = self.workspace / "sigkill.pid"
            self._set_behavior({"mode": "sigkill_self", "pidFile": str(pid_file)})

            def kill_when_ready() -> None:
                self.assertTrue(_wait_until(pid_file.exists, timeout=2.0))
                _kill_pid_force(int(pid_file.read_text(encoding="utf-8").strip()))

            killer = threading.Thread(target=kill_when_ready, daemon=True)
            killer.start()
            rsig = executor.execute(
                self.work_dir, ["sleep", "30"], mode="container", image=VALID_IMAGE,
                cpu=0.5, memory=64 * 1024 * 1024, cancel=threading.Event(),
            )
            killer.join(timeout=1.0)
            self.assertEqual(rsig["returncode"], -9)
            self.assertEqual(rsig["mode"], "container")
            self.assertEqual(self._active_containers(), [])
            calls = self._read_calls()
            self.assertEqual(calls[-1]["cmd"], "rm")
            self.assertEqual(calls[-1]["argv"], ["rm", "--force", "--ignore", calls[-2]["name"]])

    def test_fake_podman_cancel_with_blocked_pipes_and_sigterm_ignore_cleans_up(self) -> None:
        pids_file = self.workspace / "podman_pids.json"
        self._set_behavior({"mode": "blocked_pipes_ignore_term", "pidsFile": str(pids_file)})
        # Unrelated container must remain untouched.
        other = self.containers_dir / "stateport-worker-0000000000000000"
        other.write_text("keep-me", encoding="utf-8")

        cancel = threading.Event()
        broker_returned = threading.Event()

        def big_broker(_prompt: str) -> str:
            broker_returned.set()
            return "R" * (1024 * 1024)

        def trigger_cancel() -> None:
            self.assertTrue(broker_returned.wait(timeout=3.0))
            self.assertTrue(_wait_until(pids_file.exists, timeout=2.0))
            time.sleep(0.05)
            cancel.set()

        timer = threading.Thread(target=trigger_cancel, daemon=True)
        timer.start()
        start = time.monotonic()
        with mock.patch.dict(os.environ, self._env(), clear=True):
            with self.assertRaises(executor.ExecutionCancelled):
                executor.execute(
                    self.work_dir,
                    ["blocked-worker"],
                    mode="container",
                    image=VALID_IMAGE,
                    cpu=0.5,
                    memory=64 * 1024 * 1024,
                    cancel=cancel,
                    broker=big_broker,
                )
        elapsed = time.monotonic() - start
        timer.join(timeout=1.0)
        self.assertLess(elapsed, 5.0)
        podman_pid, grandchild_pid = json.loads(pids_file.read_text(encoding="utf-8"))
        self.assertTrue(_wait_until(lambda: not _pid_alive(podman_pid)))
        self.assertTrue(_wait_until(lambda: not _pid_alive(grandchild_pid)))
        self.assertEqual(self._active_containers(), [other.name])
        calls = self._read_calls()
        self.assertEqual([c["cmd"] for c in calls], ["run", "rm"])
        self.assertEqual(calls[1]["argv"], ["rm", "--force", "--ignore", calls[0]["name"]])

    def test_fake_podman_restart_after_cancel_with_real_pipe_broker(self) -> None:
        pids_file = self.workspace / "podman_restart.json"
        self._set_behavior({"mode": "blocked_pipes_ignore_term", "pidsFile": str(pids_file)})
        cancel = threading.Event()
        seen = threading.Event()

        def trigger() -> None:
            self.assertTrue(seen.wait(timeout=3.0))
            cancel.set()

        timer = threading.Thread(target=trigger, daemon=True)
        timer.start()
        with mock.patch.dict(os.environ, self._env(), clear=True):
            with self.assertRaises(executor.ExecutionCancelled):
                executor.execute(
                    self.work_dir, ["job-a"], mode="container", image=VALID_IMAGE,
                    cpu=0.5, memory=64 * 1024 * 1024, cancel=cancel,
                    broker=lambda _p: (seen.set() or "R" * (512 * 1024)),
                )
        timer.join(timeout=1.0)
        for pid in json.loads(pids_file.read_text(encoding="utf-8")):
            self.assertTrue(_wait_until(lambda p=pid: not _pid_alive(p)))
        self.assertEqual(self._active_containers(), [])

        # Immediately run a fresh container job with a clean cancel event (restart & return to idle).
        self._set_behavior({"mode": "broker_multiturn"})
        prompts: list[str] = []
        with mock.patch.dict(os.environ, self._env(), clear=True):
            res = executor.execute(
                self.work_dir, ["job-b"], mode="container", image=VALID_IMAGE,
                cpu=0.5, memory=64 * 1024 * 1024, cancel=threading.Event(),
                broker=lambda p: (prompts.append(p) or f"reply-{len(prompts)}"),
            )
        self.assertEqual(res["returncode"], 0)
        self.assertEqual(res["mode"], "container")
        self.assertEqual(res["modelTurns"], 2)
        self.assertEqual(res["stdout"], "done\n")
        self.assertEqual(prompts, ["one", "two"])
        self.assertEqual(self._active_containers(), [])
        calls = self._read_calls()
        self.assertEqual([c["cmd"] for c in calls], ["run", "rm", "run"])
        self.assertNotEqual(calls[0]["name"], calls[2]["name"])

    def test_host_hidden_linked_git_worktree_edits_without_clobber(self) -> None:
        repo, wt1, wt2 = _make_git_repo_with_hidden_worktrees(self.workspace)
        wt1_git_before = (wt1 / ".git").read_text(encoding="utf-8")
        self.assertTrue(wt1_git_before.startswith("gitdir:"))
        script = (
            "import pathlib, subprocess; "
            "p = pathlib.Path('note.txt'); "
            "p.write_text('wt1-edited\\n', encoding='utf-8'); "
            "pathlib.Path('wt1-only.txt').write_text('created\\n', encoding='utf-8'); "
            "st = subprocess.check_output(['git', 'status', '--short'], text=True); "
            "print(st, end='')"
        )
        res = executor.execute(
            wt1, [sys.executable, "-c", script], mode="host", image="",
            cpu=0.5, memory=64 * 1024 * 1024, cancel=threading.Event(),
        )
        self.assertEqual(res["returncode"], 0)
        self.assertEqual(res["mode"], "host")
        self.assertIn(" M note.txt", res["stdout"])
        self.assertIn("?? wt1-only.txt", res["stdout"])
        self.assertEqual((wt1 / ".git").read_text(encoding="utf-8"), wt1_git_before)
        self.assertEqual((wt1 / "note.txt").read_text(encoding="utf-8"), "wt1-edited\n")
        # Main repository and sibling hidden linked worktree must remain untouched.
        self.assertEqual((repo / "note.txt").read_text(encoding="utf-8"), "main-original\n")
        self.assertFalse((repo / "wt1-only.txt").exists())
        self.assertEqual(_git(repo, "status", "--short"), "")
        self.assertEqual((wt2 / "note.txt").read_text(encoding="utf-8"), "main-original\n")
        self.assertFalse((wt2 / "wt1-only.txt").exists())
        self.assertEqual(_git(wt2, "status", "--short"), "")

    def test_container_hidden_linked_git_worktree_mounts_only_worktree_and_strips_git_env(self) -> None:
        repo, wt1, wt2 = _make_git_repo_with_hidden_worktrees(self.workspace)
        wt1_git_before = (wt1 / ".git").read_text(encoding="utf-8")
        self._set_behavior({"mode": "ok"})
        env = self._env({
            "GIT_DIR": str(repo / ".git"),
            "GIT_WORK_TREE": str(repo),
            "GIT_INDEX_FILE": str(repo / ".git" / "index"),
            "STATEPORT_TEST_SECRET": "do-not-leak",
        })
        with mock.patch.dict(os.environ, env, clear=True):
            res = executor.execute(
                wt1, ["echo", "isolated"], mode="container", image=VALID_IMAGE,
                cpu=0.5, memory=64 * 1024 * 1024, cancel=threading.Event(),
            )
        self.assertEqual(res["returncode"], 0)
        self.assertEqual(res["mode"], "container")
        call = self._read_calls()[-1]
        argv = call["argv"]
        img_idx = argv.index(VALID_IMAGE)
        opts = argv[:img_idx]
        volume_flags = [a for a in opts if a.startswith("--volume=") or a in ("-v", "--mount")]
        self.assertEqual(volume_flags, [f"--volume={wt1.resolve()}:/work:rw"])
        self.assertNotIn(str(repo.resolve()), " ".join(opts))
        self.assertNotIn("GIT_DIR", call["envKeys"])
        self.assertNotIn("GIT_WORK_TREE", call["envKeys"])
        self.assertNotIn("GIT_INDEX_FILE", call["envKeys"])
        self.assertNotIn("STATEPORT_TEST_SECRET", call["envKeys"])
        self.assertEqual((wt1 / ".git").read_text(encoding="utf-8"), wt1_git_before)
        self.assertEqual(_git(repo, "status", "--short"), "")
        self.assertEqual(_git(wt2, "status", "--short"), "")
        self.assertEqual(self._active_containers(), [])


class AllPipesBlockedCancellationTests(_WorkspaceTestCase):
    def test_cancel_with_all_pipes_blocked_and_sigterm_ignored_grandchild(self) -> None:
        pids_file = self.workspace / "all_blocked.json"
        script = (
            "import json, os, signal, subprocess, sys, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "g = subprocess.Popen("
            "[sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'], "
            "stdout=sys.stdout, stderr=sys.stderr, close_fds=False"
            "); "
            f"open({str(pids_file)!r}, 'w').write(json.dumps([os.getpid(), g.pid])); "
            "os.write(1, b'{\"stateport\":\"request\",\"prompt\":\"stuck\"}\\n'); "
            "os.write(1, b'O' * 262144); "
            "os.write(2, b'E' * 262144); "
            "time.sleep(30)"
        )
        cancel = threading.Event()
        broker_called = threading.Event()

        def big_broker(_prompt: str) -> str:
            broker_called.set()
            return "X" * (1024 * 1024)

        def trigger() -> None:
            self.assertTrue(broker_called.wait(timeout=3.0))
            self.assertTrue(_wait_until(pids_file.exists, timeout=2.0))
            time.sleep(0.05)
            cancel.set()

        timer = threading.Thread(target=trigger, daemon=True)
        timer.start()
        start = time.monotonic()
        with self.assertRaises(executor.ExecutionCancelled):
            self._run_host([sys.executable, "-c", script], cancel=cancel, broker=big_broker)
        elapsed = time.monotonic() - start
        timer.join(timeout=1.0)
        self.assertLess(elapsed, 5.0)
        parent_pid, grandchild_pid = json.loads(pids_file.read_text(encoding="utf-8"))
        self.assertTrue(_wait_until(lambda: not _pid_alive(parent_pid)))
        self.assertTrue(_wait_until(lambda: not _pid_alive(grandchild_pid)))


class SchedulerExecutorIntegrationTests(_WorkspaceTestCase):
    def test_cgroup_partial_cores_pressure_equivalent_jobs_cancel_restart_and_idle(self) -> None:
        root = self.workspace / "cgroup"
        parent = root / "parent"
        child = parent / "worker"
        child.mkdir(parents=True)
        (root / "cpuset.cpus.effective").write_text("0-3\n", encoding="ascii")
        (parent / "cpu.max").write_text("150000 100000\n", encoding="ascii")
        (child / "cpu.max").write_text("200000 100000\n", encoding="ascii")
        (parent / "memory.max").write_text(str(512 * 1024 * 1024) + "\n", encoding="ascii")
        (parent / "memory.current").write_text(str(64 * 1024 * 1024) + "\n", encoding="ascii")
        (parent / "memory.stat").write_text("inactive_file 0\nfile_dirty 0\nfile_writeback 0\nshmem 0\n", encoding="ascii")
        (child / "memory.pressure").write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n", encoding="ascii")
        host_psi = self.workspace / "host_psi"
        host_psi.write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n", encoding="ascii")
        proc_cg = self.workspace / "self_cgroup"
        proc_cg.write_text("0::/parent/worker\n", encoding="ascii")

        dirs = scheduler._cgroup_dirs(proc_cg, root)
        eff_cpus, mem_free, mem_total, _allowed, _quotas = scheduler._read_cgroup_limits(
            dirs, mem_free=1024 * 1024 * 1024, mem_total=1024 * 1024 * 1024, affinity={0, 1, 2, 3}
        )
        # Ancestor cpu.max caps child at 1.5 cores -> 3 concurrent jobs at 0.5 cores each.
        self.assertAlmostEqual(eff_cpus, 1.5)
        demand = scheduler.Demand(cpu=0.5, memory=64 * 1024 * 1024)
        reserve = 64 * 1024 * 1024

        # Start with moderate PSI (20%) so idle boost admits only job 0 while jobs 1 and 2 wait.
        (child / "memory.pressure").write_text("some avg10=20.00 avg60=0.00 avg300=0.00 total=0\n", encoding="ascii")
        first_started = threading.Event()
        release_first = threading.Event()
        started_indices: list[int] = []
        started_lock = threading.Lock()
        events: list[dict[str, object]] = []
        peak_running = 0

        def sample() -> scheduler.Resources:
            psi = scheduler._read_memory_pressure(dirs, host_psi=host_psi)
            return scheduler.Resources(
                cpu_count=eff_cpus,
                memory_free=mem_free,
                memory_total=mem_total,
                cpu_busy=0.0,
                memory_pressure=psi,
            )

        def on_event(ev: dict[str, object]) -> None:
            nonlocal peak_running
            events.append(ev)
            running = ev.get("running")
            if isinstance(running, int) and running > peak_running:
                peak_running = running

        def run_equiv_job(idx: int) -> dict[str, typing.Any]:
            with started_lock:
                started_indices.append(idx)
            ws = self.workspace / f"job-{idx}"
            ws.mkdir(exist_ok=True)
            flag = ws / "go"
            if idx == 0:
                first_started.set()
                # Raise PSI above pause threshold while job 0 runs so queued jobs wait.
                (child / "memory.pressure").write_text("some avg10=30.00 avg60=0.00 avg300=0.00 total=0\n", encoding="ascii")
                self.assertTrue(release_first.wait(timeout=3.0))
                (child / "memory.pressure").write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n", encoding="ascii")
            script = (
                "import pathlib; "
                f"print('job-result:{idx}'); "
                f"pathlib.Path({str(flag)!r}).write_text('done', encoding='utf-8')"
            )
            return executor.execute(
                ws, [sys.executable, "-c", script], mode="host", image="",
                cpu=demand.cpu, memory=demand.memory, cancel=threading.Event(),
            )

        def verify_pause_then_release() -> None:
            self.assertTrue(first_started.wait(timeout=3.0))
            time.sleep(0.2)
            with started_lock:
                self.assertEqual(started_indices, [0])
            self.assertEqual(
                scheduler.capacity(sample(), demand, running=1, waiting=2, reserve=reserve),
                0,
            )
            release_first.set()

        # Confirm partial-core capacity math: unpressured = 3, moderate PSI (20%) when idle = 1.
        unpressured = scheduler.Resources(
            cpu_count=eff_cpus, memory_free=mem_free, memory_total=mem_total, cpu_busy=0.0, memory_pressure=0.0
        )
        self.assertEqual(scheduler.capacity(unpressured, demand, running=0, waiting=5, reserve=reserve), 3)
        self.assertEqual(scheduler.capacity(sample(), demand, running=0, waiting=5, reserve=reserve), 1)
        self.assertEqual(scheduler.capacity(sample(), demand, running=1, waiting=4, reserve=reserve), 0)

        watcher = threading.Thread(target=verify_pause_then_release, daemon=True)
        watcher.start()
        results = scheduler.schedule(
            [0, 1, 2], run_equiv_job, demand, reserve=reserve, sample=sample, on_event=on_event
        )
        watcher.join(timeout=1.0)
        self.assertEqual([r["returncode"] for r in results], [0, 0, 0])
        self.assertEqual([r["mode"] for r in results], ["host", "host", "host"])
        self.assertEqual([r["stdout"] for r in results], ["job-result:0\n", "job-result:1\n", "job-result:2\n"])
        self.assertLessEqual(peak_running, 3)
        self.assertEqual(events[-1], {"event": "idle", "running": 0, "waiting": 0})

        # Verify cancel stops dispatch and cleans up active worker process, then restart returns to idle.
        cancel = threading.Event()
        pid_file = self.workspace / "sched_cancel.pid"
        started = threading.Event()

        def run_cancellable(idx: int) -> dict[str, typing.Any]:
            if idx == 0:
                started.set()
            script = (
                "import os, time; "
                f"open({str(pid_file)!r}, 'a').write(str(os.getpid()) + '\\n'); "
                "time.sleep(30)"
            )
            return executor.execute(
                self.workspace, [sys.executable, "-c", script], mode="host", image="",
                cpu=demand.cpu, memory=demand.memory, cancel=cancel,
            )

        def do_cancel() -> None:
            self.assertTrue(started.wait(timeout=3.0))
            self.assertTrue(_wait_until(pid_file.exists, timeout=2.0))
            cancel.set()

        c_thread = threading.Thread(target=do_cancel, daemon=True)
        c_thread.start()
        with self.assertRaises(executor.ExecutionCancelled):
            scheduler.schedule(
                [0, 1, 2, 3], run_cancellable, demand, reserve=reserve, sample=sample
            )
        c_thread.join(timeout=1.0)
        pids = [int(ln) for ln in pid_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertTrue(pids)
        for pid in pids:
            self.assertTrue(_wait_until(lambda p=pid: not _pid_alive(p)))

        restart_events: list[dict[str, object]] = []
        restarted = scheduler.schedule(
            [0, 1],
            lambda idx: executor.execute(
                self.workspace, [sys.executable, "-c", f"print('ok-{idx}')"], mode="host",
                image="", cpu=demand.cpu, memory=demand.memory, cancel=threading.Event(),
            ),
            demand,
            reserve=reserve,
            sample=sample,
            on_event=restart_events.append,
        )
        self.assertEqual([r["stdout"] for r in restarted], ["ok-0\n", "ok-1\n"])
        self.assertEqual(restart_events[-1], {"event": "idle", "running": 0, "waiting": 0})


if __name__ == "__main__":
    unittest.main()
