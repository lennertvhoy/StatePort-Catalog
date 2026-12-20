"""One text request per invocation of an operator-supplied host model command."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable


def _stop(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def model(command: list[str], cancel: threading.Event) -> Callable[[str], str]:
    """Never use the task directory or interpret strings supplied by the worker as argv."""
    if not command or not all(isinstance(s, str) and "\x00" not in s for s in command):
        raise ValueError("Supply the local model program and its arguments.")
    argv = list(command)
    installed = argv == ["@gemini"]
    if installed:
        connector = Path(__file__).resolve().parents[1] / "gemini" / "cli.py"
        if not connector.is_file():
            raise ValueError("Use the installed Linux preview for --gemini, or pass a broker command.")
        argv = [sys.executable, "-IB", str(connector)]
    elif os.sep in argv[0]:
        argv[0] = os.path.abspath(os.path.expanduser(argv[0]))

    def ask(prompt: str) -> str:
        if cancel.is_set():
            raise InterruptedError("Model request cancelled.")
        if installed:
            request = {"model": "gemini-helium-high", "messages": [{"role": "user", "content": prompt}]}
            payload = json.dumps(request).encode()
        else:
            payload = prompt.encode()
        with tempfile.TemporaryDirectory(prefix="stateport-model-") as work:
            process = subprocess.Popen(
                argv, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
            try:
                while not cancel.is_set():
                    try:
                        out, _ = process.communicate(payload, timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        payload = None
                else:
                    raise InterruptedError("Model request cancelled.")
            finally:
                _stop(process)
                for stream in (process.stdin, process.stdout):
                    if stream is not None:
                        stream.close()
        if process.returncode:
            if installed and process.returncode in (75, 76):
                raise RuntimeError("The model account is on hold or its usage could not be verified.")
            raise RuntimeError(f"Local model command exited with status {process.returncode}.")
        try:
            reply = json.loads(out)["content"] if installed else out.decode()
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("The model command returned an unreadable answer.") from exc
        if not isinstance(reply, str) or not reply.strip():
            raise RuntimeError("The model command returned no answer.")
        return reply

    return ask
