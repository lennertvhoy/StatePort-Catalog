"""Local Linux agent executor supporting host and rootless Podman container modes.

Operator trust model:
Container mode assumes the workstation runs a user-trusted rootless Podman
installation. It isolates the worker command (read-only rootfs, dropped caps,
no-new-privileges, keep-id user namespace, workspace-only bind mount, no host
environment forwarding into the container), while passing only the minimal
session environment keys the local Podman client needs to operate. It does not
attempt to defend against a compromised local Podman binary or host kernel.
"""

from __future__ import annotations

import collections
import io
import json
import math
import os
import pathlib
import queue
import re
import selectors
import signal
import subprocess
import threading
import time
import typing
import uuid
from decimal import Decimal

_HEX64 = r"[0-9a-f]{64}"
_BARE_ID_RE = re.compile(rf"(?:sha256:)?{_HEX64}")
_DOMAIN_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
_DOMAIN = rf"{_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})*(?::[0-9]{{1,5}})?"
_PATH_COMP = r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*"
_DIGEST_REF_RE = re.compile(rf"(?:{_DOMAIN}/)?{_PATH_COMP}(?:/{_PATH_COMP})*@sha256:{_HEX64}")
_CONTAINER_NAME_RE = re.compile(r"stateport-worker-[0-9a-f]{16}")

_PODMAN_ENV_KEYS = (
    "PATH",
    "HOME",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "DBUS_SESSION_BUS_ADDRESS",
    "TMPDIR",
    "USER",
    "LOGNAME",
)

_ALLOWED_MODES = ("host", "container")
_ALLOWED_NETWORKS = ("none", "slirp4netns")
_UNSAFE_MOUNT_CHARS = frozenset(":,\x00\r\n")

_POLL_INTERVAL = 0.02
_TERM_GRACE_SECONDS = 0.5
_WAIT_TIMEOUT_SECONDS = 2.0
_JOIN_TIMEOUT_SECONDS = 0.5
_POST_EXIT_DRAIN_SECONDS = 1.0
_POST_EXIT_GRACE_SECONDS = 0.25
_IO_CHUNK_SIZE = 65536
_RM_TIMEOUT_SECONDS = 10.0
_MAX_IMAGE_LENGTH = 512
_PODMAN_CLIENT_ERROR_CODE = 125


class ExecutionCancelled(RuntimeError):
    """Raised when execution is stopped because the caller's cancel event was set."""


def _validate_workspace(workspace: pathlib.Path, *, container: bool) -> pathlib.Path:
    if not isinstance(workspace, pathlib.Path):
        raise TypeError("workspace must be a pathlib.Path")
    raw = str(workspace)
    if not raw or "\x00" in raw:
        raise ValueError("workspace path must be non-empty and contain no NUL bytes")
    resolved = workspace.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"workspace is not a directory: {resolved}")
    if container:
        resolved_str = str(resolved)
        if resolved == pathlib.Path(resolved.anchor) or resolved.parent == resolved:
            raise ValueError("workspace cannot be the filesystem root in container mode")
        if any(ch in _UNSAFE_MOUNT_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in resolved_str):
            raise ValueError(f"workspace path contains unsafe mount characters: {resolved_str!r}")
    return resolved


def _validate_command(command: list[str]) -> list[str]:
    if not isinstance(command, list) or not command:
        raise ValueError("command must be a non-empty list of strings")
    validated: list[str] = []
    for index, item in enumerate(command):
        if not isinstance(item, str):
            raise TypeError(f"command[{index}] must be a str")
        if "\x00" in item:
            raise ValueError(f"command[{index}] must not contain NUL bytes")
        if index == 0 and not item:
            raise ValueError("command[0] must be non-empty")
        validated.append(item)
    return validated


def _validate_image(image: str) -> str:
    if not isinstance(image, str) or not image:
        raise ValueError("image must be a non-empty string")
    if len(image) > _MAX_IMAGE_LENGTH:
        raise ValueError("image reference exceeds maximum length")
    if image.startswith("-"):
        raise ValueError("image must not start with '-'")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in image):
        raise ValueError("image must not contain whitespace or control characters")
    if _BARE_ID_RE.fullmatch(image):
        return image
    if _DIGEST_REF_RE.fullmatch(image):
        prefix = image.split("@", 1)[0]
        if "/" in prefix:
            domain = prefix.split("/", 1)[0]
            if ":" in domain:
                port = int(domain.rsplit(":", 1)[1])
                if not (1 <= port <= 65535):
                    raise ValueError("image registry port out of range")
        return image
    raise ValueError(
        "image must be an immutable sha256 digest-qualified reference or bare sha256 image ID"
    )


def _validate_network(network: str) -> str:
    if not isinstance(network, str) or network not in _ALLOWED_NETWORKS:
        raise ValueError(f"network must be one of {_ALLOWED_NETWORKS!r}")
    return network


def _validate_resources(cpu: float, memory: int) -> tuple[str, int]:
    if isinstance(cpu, bool) or not isinstance(cpu, (int, float)):
        raise ValueError("cpu must be a positive finite number")
    cpu_val = float(cpu)
    if not math.isfinite(cpu_val) or cpu_val <= 0:
        raise ValueError("cpu must be a positive finite number")
    cpu_str = format(Decimal(str(cpu_val)).normalize(), "f")
    if "." in cpu_str:
        cpu_str = cpu_str.rstrip("0").rstrip(".")
    if not cpu_str or cpu_str == "0":
        raise ValueError("cpu must be a positive finite number")
    if isinstance(memory, bool) or not isinstance(memory, int) or memory <= 0:
        raise ValueError("memory must be a positive integer byte count")
    return cpu_str, memory


def _podman_env() -> dict[str, str]:
    return {key: os.environ[key] for key in _PODMAN_ENV_KEYS if key in os.environ}


def _build_podman_argv(
    workspace: pathlib.Path,
    command: list[str],
    *,
    name: str,
    image: str,
    cpu_str: str,
    memory: int,
    network: str,
) -> list[str]:
    return [
        "podman",
        "run",
        "--rm",
        "--pull=never",
        "--interactive",
        f"--name={name}",
        "--label=io.stateport.role=worker",
        "--read-only",
        "--tmpfs=/tmp:rw,nosuid,nodev",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        "--userns=keep-id",
        f"--user={os.getuid()}:{os.getgid()}",
        "--env=HOME=/tmp",
        f"--network={network}",
        f"--volume={workspace}:/work:rw",
        "--workdir=/work",
        f"--cpus={cpu_str}",
        f"--memory={memory}b",
        image,
        *command,
    ]


def _unique_object_pairs_hook(pairs: list[tuple[str, typing.Any]]) -> dict[str, typing.Any]:
    obj: dict[str, typing.Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_json_constant(value: str) -> typing.NoReturn:
    raise ValueError(f"disallowed JSON constant: {value}")


def _parse_broker_request(raw_line: bytes) -> str | None:
    if not raw_line.endswith(b"\n"):
        return None
    payload = raw_line[:-1]
    if payload.endswith(b"\r"):
        payload = payload[:-1]
    if not (payload.startswith(b"{") and payload.endswith(b"}")):
        return None
    try:
        text = payload.decode("utf-8")
        obj = json.loads(
            text,
            object_pairs_hook=_unique_object_pairs_hook,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(obj, dict) or len(obj) != 2:
        return None
    if set(obj.keys()) != {"stateport", "prompt"}:
        return None
    prompt = obj["prompt"]
    if obj["stateport"] != "request" or not isinstance(prompt, str):
        return None
    try:
        prompt.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return prompt


def _format_broker_response(text: str) -> bytes:
    if not isinstance(text, str):
        raise TypeError("broker must return a str")
    return (
        json.dumps({"stateport": "response", "text": text}, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")


def _get_fd(stream: typing.Any) -> int | None:
    if stream is None:
        return None
    fileno = getattr(stream, "fileno", None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


def _child_exited_no_reap(proc: subprocess.Popen[bytes]) -> bool:
    if proc.returncode is not None:
        return True
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 1:
        try:
            info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            return info is not None
        except (ChildProcessError, OSError, AttributeError, NotImplementedError):
            pass
    return proc.poll() is not None


def _safe_killpg(pid: int | None, sig: int) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    if pid == os.getpid() or pid == os.getpgrp():
        return False
    try:
        if os.getpgid(pid) != pid:
            return False
        os.killpg(pid, sig)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _reap_after_exit(proc: subprocess.Popen[bytes]) -> None:
    if proc.returncode is not None:
        return
    _safe_killpg(getattr(proc, "pid", None), signal.SIGKILL)
    try:
        proc.wait(timeout=_WAIT_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.returncode is not None:
        return
    pid = getattr(proc, "pid", None)
    if not _safe_killpg(pid, signal.SIGTERM):
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            pass

    deadline = time.monotonic() + _TERM_GRACE_SECONDS
    while time.monotonic() < deadline:
        if _child_exited_no_reap(proc):
            break
        time.sleep(0.02)

    if proc.returncode is None and not _safe_killpg(pid, signal.SIGKILL):
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    if proc.returncode is None:
        try:
            proc.wait(timeout=_WAIT_TIMEOUT_SECONDS)
        except (subprocess.TimeoutExpired, OSError):
            pass


def _needs_container_removal(
    *,
    normal_exit: bool,
    cancelled: bool,
    returncode: int | None,
) -> bool:
    if cancelled or not normal_exit or returncode is None:
        return True
    # Negative codes mean the podman client died by signal; 125 is a Podman client/engine error.
    # Normal container exits (including nonzero app exits) are cleaned up by --rm.
    return returncode < 0 or returncode == _PODMAN_CLIENT_ERROR_CODE


def _remove_container(container_name: str, env: dict[str, str]) -> None:
    if not _CONTAINER_NAME_RE.fullmatch(container_name):
        raise ValueError(f"refusing to remove non-worker container name: {container_name!r}")
    try:
        subprocess.run(
            ["podman", "rm", "--force", "--ignore", container_name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=_RM_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _close_quietly(stream: typing.Any) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except OSError:
        pass


def _run_selector_loop(
    proc: subprocess.Popen[bytes],
    *,
    stdout_fd: int,
    stderr_fd: int,
    stdin_fd: int | None,
    cancel: threading.Event,
    broker: typing.Callable[[str], str] | None,
    stdout_chunks: list[bytes],
    stderr_chunks: list[bytes],
) -> tuple[bool, bool, int]:
    """Multiplex nonblocking stdout/stderr reads and stdin writes on the executing thread."""
    os.set_blocking(stdout_fd, False)
    os.set_blocking(stderr_fd, False)
    if stdin_fd is not None:
        os.set_blocking(stdin_fd, False)

    stdout_open = True
    stderr_open = True
    stdin_open = stdin_fd is not None and broker is not None
    stdin_registered = False
    stdin_buf = bytearray()
    stdin_offset = 0
    pending = bytearray()
    pending_requests: collections.deque[str] = collections.deque()
    model_turns = 0
    child_exited = False
    post_exit_deadline: float | None = None
    normal_exit = False
    cancelled = False

    with selectors.DefaultSelector() as sel:
        sel.register(stdout_fd, selectors.EVENT_READ, "stdout")
        sel.register(stderr_fd, selectors.EVENT_READ, "stderr")

        def _update_stdin_reg() -> None:
            nonlocal stdin_registered
            if not stdin_open or stdin_fd is None:
                return
            want_write = stdin_offset < len(stdin_buf)
            if want_write and not stdin_registered:
                sel.register(stdin_fd, selectors.EVENT_WRITE, "stdin")
                stdin_registered = True
            elif not want_write and stdin_registered:
                sel.unregister(stdin_fd)
                stdin_registered = False

        def _close_stdin() -> None:
            nonlocal stdin_open, stdin_registered, stdin_offset
            if stdin_registered and stdin_fd is not None:
                sel.unregister(stdin_fd)
                stdin_registered = False
            stdin_open = False
            stdin_buf.clear()
            stdin_offset = 0
            pending_requests.clear()
            _close_quietly(proc.stdin)

        def _write_stdin_once() -> None:
            nonlocal stdin_offset
            if not stdin_open or stdin_fd is None or stdin_offset >= len(stdin_buf):
                _update_stdin_reg()
                return
            end = min(len(stdin_buf), stdin_offset + _IO_CHUNK_SIZE)
            try:
                written = os.write(stdin_fd, memoryview(stdin_buf)[stdin_offset:end])
            except BlockingIOError:
                _update_stdin_reg()
                return
            except (BrokenPipeError, OSError):
                _close_stdin()
                return
            if written > 0:
                stdin_offset += written
            if stdin_offset >= len(stdin_buf):
                stdin_buf.clear()
                stdin_offset = 0
            _update_stdin_reg()

        def _dispatch_prompt(prompt: str) -> None:
            nonlocal model_turns, cancelled
            if cancel.is_set():
                cancelled = True
                return
            assert broker is not None
            reply = broker(prompt)
            model_turns += 1
            if cancel.is_set():
                cancelled = True
                return
            response_bytes = _format_broker_response(reply)
            if stdin_open:
                stdin_buf.extend(response_bytes)
                _write_stdin_once()

        def _handle_stdout_bytes(chunk: bytes) -> None:
            nonlocal cancelled
            if broker is None:
                stdout_chunks.append(chunk)
                return
            pending.extend(chunk)
            pos = 0
            while True:
                nl = pending.find(b"\n", pos)
                if nl == -1:
                    if pos:
                        del pending[:pos]
                    break
                line = bytes(pending[pos : nl + 1])
                pos = nl + 1
                prompt = _parse_broker_request(line)
                if prompt is None:
                    stdout_chunks.append(line)
                    continue
                if cancel.is_set():
                    cancelled = True
                    del pending[:pos]
                    return
                if not stdin_open:
                    continue
                if stdin_offset < len(stdin_buf) or pending_requests:
                    pending_requests.append(prompt)
                    continue
                _dispatch_prompt(prompt)
                if cancelled:
                    del pending[:pos]
                    return

        def _close_read_stream(tag: str, fd: int, stream: typing.Any) -> None:
            nonlocal stdout_open, stderr_open
            sel.unregister(fd)
            _close_quietly(stream)
            if tag == "stdout":
                stdout_open = False
                if pending:
                    stdout_chunks.append(bytes(pending))
                    pending.clear()
            else:
                stderr_open = False

        while True:
            if cancel.is_set():
                cancelled = True
                break

            if not child_exited and _child_exited_no_reap(proc):
                _reap_after_exit(proc)
                child_exited = True
                post_exit_deadline = time.monotonic() + _POST_EXIT_DRAIN_SECONDS

            if child_exited and not stdout_open and not stderr_open:
                normal_exit = True
                break

            deadline_expired = False
            if post_exit_deadline is not None:
                remaining = post_exit_deadline - time.monotonic()
                if remaining <= 0:
                    deadline_expired = True
                    timeout = 0.0
                else:
                    timeout = min(_POLL_INTERVAL, remaining)
            else:
                timeout = _POLL_INTERVAL

            events = sel.select(timeout=timeout)
            for key, _mask in events:
                if cancel.is_set():
                    cancelled = True
                    break
                tag = key.data
                if tag == "stdin":
                    _write_stdin_once()
                    continue
                try:
                    chunk = os.read(key.fd, _IO_CHUNK_SIZE)
                except BlockingIOError:
                    continue
                except OSError:
                    _close_read_stream(tag, key.fd, proc.stdout if tag == "stdout" else proc.stderr)
                    continue
                if not chunk:
                    _close_read_stream(tag, key.fd, proc.stdout if tag == "stdout" else proc.stderr)
                    continue
                if tag == "stdout":
                    _handle_stdout_bytes(chunk)
                    if cancelled:
                        break
                else:
                    stderr_chunks.append(chunk)

            if cancelled:
                break

            if stdin_open and stdin_offset >= len(stdin_buf) and pending_requests:
                if cancel.is_set():
                    cancelled = True
                    break
                _dispatch_prompt(pending_requests.popleft())
                if cancelled:
                    break

            if deadline_expired and (
                not events
                or (
                    post_exit_deadline is not None
                    and time.monotonic() >= post_exit_deadline + _POST_EXIT_GRACE_SECONDS
                )
            ):
                normal_exit = True
                break

    if pending and not cancelled:
        stdout_chunks.append(bytes(pending))
        pending.clear()
    return normal_exit, cancelled, model_turns


def _read_chunk(stream: typing.Any, size: int = _IO_CHUNK_SIZE) -> bytes:
    read1 = getattr(stream, "read1", None)
    data = read1(size) if callable(read1) else stream.read(size)
    if not data:
        return b""
    return bytes(data) if not isinstance(data, bytes) else data


def _drain_to_queue(stream: typing.Any, target: queue.Queue[bytes | None]) -> None:
    try:
        while True:
            chunk = _read_chunk(stream)
            if not chunk:
                break
            target.put(chunk)
    except (OSError, ValueError):
        pass
    finally:
        target.put(None)


def _run_mock_stream_loop(
    proc: subprocess.Popen[bytes],
    *,
    cancel: threading.Event,
    broker: typing.Callable[[str], str] | None,
    stdout_chunks: list[bytes],
    stderr_chunks: list[bytes],
) -> tuple[bool, bool, int]:
    """Fallback for unit-test mocks whose fake streams lack OS file descriptors."""
    stdout_q: queue.Queue[bytes | None] = queue.Queue()
    stderr_q: queue.Queue[bytes | None] = queue.Queue()
    threads: list[threading.Thread] = []

    if proc.stderr is not None:
        t_err = threading.Thread(target=_drain_to_queue, args=(proc.stderr, stderr_q), daemon=True)
        t_err.start()
        threads.append(t_err)
    if proc.stdout is not None:
        t_out = threading.Thread(target=_drain_to_queue, args=(proc.stdout, stdout_q), daemon=True)
        t_out.start()
        threads.append(t_out)
    else:
        stdout_q.put(None)

    pending = bytearray()
    model_turns = 0
    stdout_eof = False
    child_exited = False
    post_exit_deadline: float | None = None
    normal_exit = False
    cancelled = False

    def _handle_chunk(chunk: bytes) -> None:
        nonlocal model_turns, cancelled
        if broker is None:
            stdout_chunks.append(chunk)
            return
        pending.extend(chunk)
        pos = 0
        while True:
            nl = pending.find(b"\n", pos)
            if nl == -1:
                if pos:
                    del pending[:pos]
                break
            line = bytes(pending[pos : nl + 1])
            pos = nl + 1
            prompt = _parse_broker_request(line)
            if prompt is None:
                stdout_chunks.append(line)
                continue
            if cancel.is_set():
                cancelled = True
                del pending[:pos]
                return
            reply = broker(prompt)
            model_turns += 1
            if cancel.is_set():
                cancelled = True
                del pending[:pos]
                return
            response_bytes = _format_broker_response(reply)
            if proc.stdin is not None:
                try:
                    proc.stdin.write(response_bytes)
                    proc.stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    pass

    try:
        while True:
            if cancel.is_set():
                cancelled = True
                break
            if not child_exited and _child_exited_no_reap(proc):
                _reap_after_exit(proc)
                child_exited = True
                post_exit_deadline = time.monotonic() + _POST_EXIT_DRAIN_SECONDS
            if child_exited and stdout_eof:
                normal_exit = True
                break
            if stdout_eof:
                if post_exit_deadline is not None and time.monotonic() >= post_exit_deadline:
                    normal_exit = True
                    break
                time.sleep(_POLL_INTERVAL)
                continue
            try:
                item = stdout_q.get(timeout=_POLL_INTERVAL)
            except queue.Empty:
                if post_exit_deadline is not None and time.monotonic() >= post_exit_deadline:
                    normal_exit = True
                    break
                continue
            if item is None:
                stdout_eof = True
                continue
            _handle_chunk(item)
            if cancelled:
                break
    finally:
        for t in threads:
            t.join(timeout=_JOIN_TIMEOUT_SECONDS if normal_exit else 0.1)
        while True:
            try:
                err_item = stderr_q.get_nowait()
            except queue.Empty:
                break
            if err_item is not None:
                stderr_chunks.append(err_item)

    if pending and not cancelled:
        stdout_chunks.append(bytes(pending))
        pending.clear()
    return normal_exit, cancelled, model_turns


def execute(
    workspace: pathlib.Path,
    command: list[str],
    *,
    mode: str,
    image: str,
    cpu: float,
    memory: int,
    cancel: threading.Event,
    broker: typing.Callable[[str], str] | None = None,
    network: str = "none",
) -> dict[str, typing.Any]:
    """Execute a command in host mode or an isolated rootless Podman container.

    Container mode trusts the local user-owned rootless Podman installation and
    only removes the unique container name generated for this invocation when
    cancellation, exception, client failure (exit 125), or signal termination
    prevents automatic ``--rm`` cleanup.
    """
    if not isinstance(mode, str) or mode not in _ALLOWED_MODES:
        raise ValueError(f"mode must be one of {_ALLOWED_MODES!r}")
    is_container = mode == "container"
    if cancel is None or not callable(getattr(cancel, "is_set", None)):
        raise TypeError("cancel must be a threading.Event")
    if broker is not None and not callable(broker):
        raise TypeError("broker must be callable or None")

    resolved_workspace = _validate_workspace(workspace, container=is_container)
    validated_command = _validate_command(command)
    validated_network = _validate_network(network)

    container_name: str | None = None
    podman_env: dict[str, str] | None = None
    if is_container:
        validated_image = _validate_image(image)
        cpu_str, validated_memory = _validate_resources(cpu, memory)
        container_name = f"stateport-worker-{uuid.uuid4().hex[:16]}"
        podman_env = _podman_env()
        argv = _build_podman_argv(
            resolved_workspace,
            validated_command,
            name=container_name,
            image=validated_image,
            cpu_str=cpu_str,
            memory=validated_memory,
            network=validated_network,
        )
        popen_cwd: pathlib.Path | None = None
        popen_env: dict[str, str] | None = podman_env
    else:
        argv = validated_command
        popen_cwd = resolved_workspace
        popen_env = None

    if cancel.is_set():
        raise ExecutionCancelled("execution cancelled before start")

    start_time = time.monotonic()
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    model_turns = 0
    proc: subprocess.Popen[bytes] | None = None
    normal_exit = False
    cancelled = False

    try:
        proc = subprocess.Popen(
            argv,
            cwd=popen_cwd,
            env=popen_env,
            stdin=subprocess.PIPE if broker is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=True,
        )

        stdout_fd = _get_fd(proc.stdout)
        stderr_fd = _get_fd(proc.stderr)
        stdin_fd = _get_fd(proc.stdin) if broker is not None else None
        use_selector = (
            stdout_fd is not None
            and stderr_fd is not None
            and (broker is None or stdin_fd is not None)
        )

        if use_selector:
            assert stdout_fd is not None and stderr_fd is not None
            normal_exit, cancelled, model_turns = _run_selector_loop(
                proc,
                stdout_fd=stdout_fd,
                stderr_fd=stderr_fd,
                stdin_fd=stdin_fd,
                cancel=cancel,
                broker=broker,
                stdout_chunks=stdout_chunks,
                stderr_chunks=stderr_chunks,
            )
        else:
            normal_exit, cancelled, model_turns = _run_mock_stream_loop(
                proc,
                cancel=cancel,
                broker=broker,
                stdout_chunks=stdout_chunks,
                stderr_chunks=stderr_chunks,
            )

        if cancelled:
            raise ExecutionCancelled("execution cancelled")
    finally:
        if proc is not None:
            if not normal_exit:
                _terminate_process_group(proc)
            elif proc.returncode is None:
                _reap_after_exit(proc)

            if (
                is_container
                and container_name is not None
                and podman_env is not None
                and _needs_container_removal(
                    normal_exit=normal_exit,
                    cancelled=cancelled,
                    returncode=proc.returncode,
                )
            ):
                _remove_container(container_name, podman_env)

            _close_quietly(proc.stdin)
            _close_quietly(proc.stdout)
            _close_quietly(proc.stderr)

    elapsed = max(0.0, time.monotonic() - start_time)
    returncode = proc.returncode if proc is not None and proc.returncode is not None else -1
    return {
        "returncode": returncode,
        "stdout": b"".join(stdout_chunks).decode("utf-8", errors="replace"),
        "stderr": b"".join(stderr_chunks).decode("utf-8", errors="replace"),
        "elapsedSeconds": elapsed,
        "mode": mode,
        "modelTurns": model_turns,
    }
