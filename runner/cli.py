#!/usr/bin/env python3
"""Public Linux StatePort elastic workers CLI."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import errno
import fcntl
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import sys
import tempfile
import threading
import time
from types import ModuleType
from typing import Any

__all__ = ["DEFAULT_CONFIG", "main"]

_HERE = Path(__file__).resolve().parent
_TRUSTED_SIBLINGS = frozenset({"scheduler", "executor", "bridge"})

DEFAULT_IMAGE = (
    "docker.io/library/python@sha256:"
    "d6e0850f13fda0e2305d4c3c1c2f7930fe1042d34ddd958e49bba6ef685d0bb2"
)
VALID_MODES = frozenset({"host", "container"})
VALID_NETWORKS = frozenset({"none", "slirp4netns"})
CONFIG_KEYS = frozenset({"mode", "image", "cpu", "memoryMiB", "reserveMiB", "network"})
REQUIRED_JOB_KEYS = ("returncode", "stdout", "stderr", "elapsedSeconds", "mode", "modelTurns")
ALLOWED_EVENT_KEYS = frozenset(
    {
        "event",
        "running",
        "waiting",
        "index",
        "elapsedSeconds",
        "queueWaitSeconds",
        "runSeconds",
        "reason",
        "category",
        "detail",
        "factors",
    }
)
_GEMINI_PROVIDER = "gemini-helium-high"
_VALID_WAIT_CODES = frozenset(
    {
        "queue_lock_held",
        "infeasible_cpu",
        "infeasible_reserve",
        "infeasible_memory",
        "cpu_busy_pause",
        "memory_pressure_pause",
        "cpu_slots_exhausted",
        "cpu_busy_limit",
        "memory_reserve",
        "memory_startup_reservation",
        "memory_slots_exhausted",
        "memory_pressure_throttle",
    }
)
_VALID_WAIT_CATEGORIES = frozenset({"cpu", "memory", "infeasible", "queue"})
_MAX_WAIT_DETAIL_LEN = 256

DEFAULT_CONFIG: dict[str, Any] = {
    "mode": "host",
    "image": DEFAULT_IMAGE,
    "cpu": 1.0,
    "memoryMiB": 256,
    "reserveMiB": 1024,
    "network": "none",
}

_MAX_CONFIG_BYTES = 64 * 1024
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,511}$")
_DIGEST_RE = re.compile(r"^[a-z0-9]+(?:[+._-][a-z0-9]+)*:[0-9a-fA-F]{32,128}$")
_LOCK_POLL_S = 0.05
_MIB = 1024 * 1024
_EPS = 1e-9


class WorkerCLIError(Exception):
    """Expected CLI or validation error reported without a traceback."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


def _import_sibling(name: str) -> ModuleType:
    if name not in _TRUSTED_SIBLINGS:
        raise WorkerCLIError(f"refusing to import untrusted module {name!r}", exit_code=1)
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    path = _HERE / f"{name}.py"
    if not path.is_file():
        raise WorkerCLIError(f"missing required sibling module: {name}.py", exit_code=1)
    here_str = str(_HERE)
    if here_str not in sys.path:
        sys.path.insert(0, here_str)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise WorkerCLIError(f"cannot load sibling module: {name}.py", exit_code=1)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(name, None)
        raise WorkerCLIError(f"failed to load sibling module {name}.py: {type(exc).__name__}: {exc}") from None
    return module


def _state_dir() -> Path:
    override = os.environ.get("STATEPORT_WORKERS_HOME")
    if override is not None and override.strip():
        return Path(override).expanduser().resolve(strict=False)
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg is not None and xdg.strip():
        xdg_path = Path(xdg)
        if xdg_path.is_absolute():
            return (xdg_path / "stateport" / "workers").resolve(strict=False)
    return (Path.home() / ".local" / "state" / "stateport" / "workers").resolve(strict=False)


def _check_owner(st: os.stat_result, path: Path) -> None:
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise WorkerCLIError(f"refusing to use path owned by another user: {path}", exit_code=1)


def _ensure_private_dir(path: Path) -> None:
    try:
        if path.is_symlink():
            raise WorkerCLIError(f"refusing symlink state directory: {path}", exit_code=1)
        if not path.exists():
            path.mkdir(parents=True, mode=0o700, exist_ok=True)
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode):
            raise WorkerCLIError(f"state path is not a directory: {path}", exit_code=1)
        _check_owner(st, path)
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(path, 0o700)
    except OSError as exc:
        raise WorkerCLIError(f"cannot prepare state directory {path}: {exc.strerror or exc}", exit_code=1) from None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    if path.is_symlink():
        raise WorkerCLIError(f"refusing to overwrite symlink: {path}", exit_code=1)
    if path.exists() and not path.is_file():
        raise WorkerCLIError(f"refusing to overwrite non-regular file: {path}", exit_code=1)

    encoded = (json.dumps(payload, indent=2, allow_nan=False) + "\n").encode("utf-8")
    tmp_path: str | None = None
    fd: int | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        os.fchmod(fd, 0o600)
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp_path, path)
        tmp_path = None
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            os.close(dir_fd)
    except OSError as exc:
        raise WorkerCLIError(f"cannot write {path}: {exc.strerror or exc}", exit_code=1) from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _is_real_int(value: Any) -> bool:
    return type(value) is int


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_mode(value: Any) -> str:
    if type(value) is not str or value not in VALID_MODES:
        raise WorkerCLIError(f"invalid mode {value!r}; expected one of: host, container", exit_code=2)
    return value


def _validate_network(value: Any) -> str:
    if type(value) is not str or value not in VALID_NETWORKS:
        raise WorkerCLIError(f"invalid network {value!r}; expected one of: none, slirp4netns", exit_code=2)
    return value


def _validate_image(value: Any) -> str:
    if type(value) is not str or not _IMAGE_RE.fullmatch(value):
        raise WorkerCLIError("invalid container image reference", exit_code=2)
    if "@" in value:
        parts = value.split("@")
        if len(parts) != 2 or not parts[0] or not _DIGEST_RE.fullmatch(parts[1]):
            raise WorkerCLIError("invalid container image digest reference", exit_code=2)
    if ".." in value.split("/"):
        raise WorkerCLIError("invalid container image path segment", exit_code=2)
    return value


def _validate_cpu(value: Any) -> float:
    if not _is_real_number(value):
        raise WorkerCLIError(f"cpu must be a finite number > 0, got {value!r}", exit_code=2)
    cpu = float(value)
    if not math.isfinite(cpu) or cpu <= 0.0:
        raise WorkerCLIError(f"cpu must be finite and > 0, got {value!r}", exit_code=2)
    return cpu


def _validate_memory_mib(value: Any) -> int:
    if not _is_real_int(value) or value <= 0:
        raise WorkerCLIError(f"memoryMiB must be an integer > 0, got {value!r}", exit_code=2)
    return value


def _validate_reserve_mib(value: Any) -> int:
    if not _is_real_int(value) or value < 0:
        raise WorkerCLIError(f"reserveMiB must be an integer >= 0, got {value!r}", exit_code=2)
    return value


_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "mode": _validate_mode,
    "image": _validate_image,
    "cpu": _validate_cpu,
    "memoryMiB": _validate_memory_mib,
    "reserveMiB": _validate_reserve_mib,
    "network": _validate_network,
}


def _validate_config_mapping(raw: Any) -> dict[str, Any]:
    if type(raw) is not dict:
        raise WorkerCLIError("config must be a JSON object", exit_code=1)
    unknown = sorted(set(raw.keys()) - CONFIG_KEYS)
    if unknown:
        raise WorkerCLIError(f"config contains unexpected keys: {', '.join(str(k) for k in unknown)}", exit_code=1)
    validated = dict(DEFAULT_CONFIG)
    for key, value in raw.items():
        try:
            validated[key] = _VALIDATORS[key](value)
        except WorkerCLIError as exc:
            raise WorkerCLIError(f"invalid config field {key!r}: {exc.message}", exit_code=1) from None
    return validated


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token!r}")


def _read_strict_json_file(path: Path) -> Any:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd: int | None = None
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorkerCLIError(f"config path is not a regular file: {path}", exit_code=1)
        _check_owner(st, path)
        if st.st_size > _MAX_CONFIG_BYTES:
            raise WorkerCLIError(f"config file exceeds {_MAX_CONFIG_BYTES} bytes: {path}", exit_code=1)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_CONFIG_BYTES:
                raise WorkerCLIError(f"config file exceeds {_MAX_CONFIG_BYTES} bytes: {path}", exit_code=1)
            chunks.append(chunk)
        text = b"".join(chunks).decode("utf-8")
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WorkerCLIError(f"refusing symlink config file: {path}", exit_code=1) from None
        raise WorkerCLIError(f"cannot read config file {path}: {exc.strerror or exc}", exit_code=1) from None
    except UnicodeDecodeError:
        raise WorkerCLIError(f"config file is not valid UTF-8: {path}", exit_code=1) from None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        return json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise WorkerCLIError(f"invalid config JSON in {path}: {exc}", exit_code=1) from None


def _load_config(state_dir: Path) -> tuple[dict[str, Any], Path]:
    config_path = state_dir / "config.json"
    try:
        os.lstat(config_path)
    except FileNotFoundError:
        return dict(DEFAULT_CONFIG), config_path
    except OSError as exc:
        raise WorkerCLIError(f"cannot access config file {config_path}: {exc.strerror or exc}", exit_code=1) from None
    raw = _read_strict_json_file(config_path)
    return _validate_config_mapping(raw), config_path


def _merge_cli_overrides(base: Mapping[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    merged = dict(base)
    mapping = (
        ("mode", args.mode),
        ("image", args.image),
        ("cpu", args.cpu),
        ("memoryMiB", args.memory_mib),
        ("reserveMiB", args.reserve_mib),
        ("network", args.network),
    )
    for key, value in mapping:
        if value is not None:
            merged[key] = _VALIDATORS[key](value)
    return merged


def _parse_broker_argv(raw: str) -> list[str]:
    if "\x00" in raw:
        raise WorkerCLIError("--broker must not contain NUL bytes", exit_code=2)
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise WorkerCLIError(f"--broker must be a JSON string array: {exc}", exit_code=2) from None
    if type(parsed) is not list or not parsed:
        raise WorkerCLIError("--broker must be a non-empty JSON array of strings", exit_code=2)
    result: list[str] = []
    for item in parsed:
        if type(item) is not str or "\x00" in item:
            raise WorkerCLIError("--broker entries must be strings without NUL bytes", exit_code=2)
        result.append(item)
    if not result[0]:
        raise WorkerCLIError("--broker executable must be non-empty", exit_code=2)
    return result


def _validate_command(command: Sequence[str] | None) -> list[str]:
    if command is None or len(command) == 0:
        raise WorkerCLIError("run requires '-- COMMAND [ARGS...]'", exit_code=2)
    cleaned: list[str] = []
    for arg in command:
        if type(arg) is not str or "\x00" in arg:
            raise WorkerCLIError("command arguments must be strings without NUL bytes", exit_code=2)
        cleaned.append(arg)
    if not cleaned[0]:
        raise WorkerCLIError("command executable must be non-empty", exit_code=2)
    return cleaned


def _validate_workspaces(raw_paths: Sequence[str] | None) -> list[Path]:
    if not raw_paths:
        raise WorkerCLIError("run requires at least one --workspace PATH", exit_code=2)
    resolved_list: list[Path] = []
    seen_ids: dict[tuple[int, int], Path] = {}
    for raw in raw_paths:
        if not raw or not raw.strip() or "\x00" in raw:
            raise WorkerCLIError(f"invalid workspace path: {raw!r}", exit_code=2)
        candidate = Path(raw).expanduser()
        try:
            resolved = candidate.resolve(strict=True)
            st = os.stat(resolved)
        except OSError as exc:
            raise WorkerCLIError(f"workspace path does not exist or is inaccessible: {raw} ({exc.strerror or exc})", exit_code=2) from None
        if not stat.S_ISDIR(st.st_mode):
            raise WorkerCLIError(f"workspace path is not a directory: {raw}", exit_code=2)
        if resolved == Path(resolved.anchor) or resolved.parent == resolved:
            raise WorkerCLIError(f"workspace path cannot be filesystem root: {raw}", exit_code=2)
        dev_ino = (st.st_dev, st.st_ino)
        if dev_ino in seen_ids:
            raise WorkerCLIError(f"duplicate workspace path (including symlink alias): {raw}", exit_code=2)
        for prev in resolved_list:
            if resolved == prev:
                raise WorkerCLIError(f"duplicate workspace path (including symlink alias): {raw}", exit_code=2)
            if resolved.is_relative_to(prev) or prev.is_relative_to(resolved):
                raise WorkerCLIError(f"overlapping workspace paths are not allowed: {raw}", exit_code=2)
        seen_ids[dev_ino] = resolved
        resolved_list.append(resolved)
    return resolved_list


def _open_lock_file(lock_path: Path, *, create: bool) -> int | None:
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    if create:
        _ensure_private_dir(lock_path.parent)
        flags |= os.O_CREAT
    try:
        fd = os.open(lock_path, flags, 0o600)
    except FileNotFoundError:
        if not create:
            return None
        raise WorkerCLIError(f"cannot open lock file: {lock_path}", exit_code=1) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WorkerCLIError(f"refusing symlink lock file: {lock_path}", exit_code=1) from None
        raise WorkerCLIError(f"cannot open lock file {lock_path}: {exc.strerror or exc}", exit_code=1) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorkerCLIError(f"lock path is not a regular file: {lock_path}", exit_code=1)
        _check_owner(st, lock_path)
        if create and stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        raise
    return fd


def _probe_active_runs(state_dir: Path) -> int:
    lock_path = state_dir / "queue.lock"
    fd = _open_lock_file(lock_path, create=False)
    if fd is None:
        return 0
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return 1
            raise WorkerCLIError(f"cannot inspect lock file {lock_path}: {exc.strerror or exc}", exit_code=1) from None
        fcntl.flock(fd, fcntl.LOCK_UN)
        return 0
    finally:
        os.close(fd)


def _acquire_queue_lock(lock_path: Path, cancel: threading.Event) -> int | None:
    fd = _open_lock_file(lock_path, create=True)
    assert fd is not None
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                pass
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise WorkerCLIError(f"cannot lock queue {lock_path}: {exc.strerror or exc}", exit_code=1) from None
            if cancel.wait(_LOCK_POLL_S):
                os.close(fd)
                return None
    except BaseException:
        os.close(fd)
        raise


def _release_queue_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _validate_job_result(value: Any) -> tuple[bool, dict[str, Any]]:
    if type(value) is not dict:
        return False, {"error": "invalid result type"}
    missing = [key for key in REQUIRED_JOB_KEYS if key not in value]
    if missing:
        return False, {"error": f"missing required job keys: {', '.join(missing)}"}
    rc = value["returncode"]
    elapsed = value["elapsedSeconds"]
    turns = value["modelTurns"]
    if not _is_real_int(rc):
        return False, {"error": "invalid returncode"}
    if type(value["stdout"]) is not str or type(value["stderr"]) is not str:
        return False, {"error": "invalid stdout/stderr type"}
    if not _is_real_number(elapsed) or not math.isfinite(float(elapsed)) or float(elapsed) < 0.0:
        return False, {"error": "invalid elapsedSeconds"}
    if type(value["mode"]) is not str or not value["mode"]:
        return False, {"error": "invalid mode"}
    if not _is_real_int(turns) or turns < 0:
        return False, {"error": "invalid modelTurns"}
    return True, {}


def _engine_for_mode(mode: str | None) -> str | None:
    if mode == "container":
        return "podman"
    if mode == "host":
        return "host"
    return None


def _isolation_for_mode(effective_mode: str | None) -> str:
    if effective_mode == "container":
        return "container"
    if effective_mode == "host":
        return "none"
    return "unknown"


def _provider_for_args(args: argparse.Namespace) -> str | None:
    if args.gemini:
        return _GEMINI_PROVIDER
    if args.broker is not None:
        return "broker"
    return None


def _coverage_to_dict(coverage: Any) -> dict[str, Any] | None:
    if coverage is None:
        return None
    bool_fields = (
        ("cgroup_v2", "cgroupV2"),
        ("cpuset_active", "cpusetActive"),
        ("cpu_quota_active", "cpuQuotaActive"),
        ("cgroup_cpu_stat_active", "cgroupCpuStatActive"),
        ("memory_max_active", "memoryMaxActive"),
        ("memory_current_active", "memoryCurrentActive"),
        ("memory_stat_active", "memoryStatActive"),
        ("memory_pressure_active", "memoryPressureActive"),
        ("host_meminfo_active", "hostMeminfoActive"),
        ("host_memory_pressure_active", "hostMemoryPressureActive"),
    )
    dirs_inspected = getattr(coverage, "dirs_inspected", None)
    host_cpu_source = getattr(coverage, "host_cpu_source", None)
    if not _is_real_int(dirs_inspected) or dirs_inspected < 0:
        return None
    if type(host_cpu_source) is not str or host_cpu_source not in ("proc_stat", "loadavg", "unavailable"):
        return None
    out: dict[str, Any] = {
        "dirsInspected": dirs_inspected,
        "hostCpuSource": host_cpu_source,
    }
    for src, dst in bool_fields:
        val = getattr(coverage, src, None)
        if type(val) is not bool:
            return None
        out[dst] = val
    return out


def _wait_reason_to_dict(reason: Any) -> dict[str, Any] | None:
    if reason is None:
        return None
    code = getattr(reason, "code", None)
    category = getattr(reason, "category", None)
    detail = getattr(reason, "detail", None)
    factors = getattr(reason, "factors", None)
    if type(code) is not str or code not in _VALID_WAIT_CODES:
        return None
    if type(category) is not str or category not in _VALID_WAIT_CATEGORIES:
        return None
    if type(detail) is not str or not detail:
        return None
    clean_factors = (
        [f for f in factors if type(f) is str and f in _VALID_WAIT_CODES]
        if isinstance(factors, (list, tuple))
        else [code]
    )
    return {
        "code": code,
        "category": category,
        "detail": detail[:_MAX_WAIT_DETAIL_LEN],
        "factors": clean_factors or [code],
    }


def _queue_lock_wait_reason() -> dict[str, Any]:
    return {
        "code": "queue_lock_held",
        "category": "queue",
        "detail": "Another workspace batch holds the queue lock.",
        "factors": ["queue_lock_held"],
    }


def _sanitize_event_for_receipt(event: Mapping[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key in ALLOWED_EVENT_KEYS:
        if key not in event:
            continue
        val = event[key]
        if key == "event" and type(val) is str:
            clean[key] = val
        elif key in ("running", "waiting", "index") and _is_real_int(val):
            clean[key] = val
        elif key in ("elapsedSeconds", "queueWaitSeconds", "runSeconds") and _is_real_number(val) and math.isfinite(float(val)) and float(val) >= 0.0:
            clean[key] = round(float(val), 6)
        elif key == "reason" and type(val) is str and val in _VALID_WAIT_CODES:
            clean[key] = val
        elif key == "category" and type(val) is str and val in _VALID_WAIT_CATEGORIES:
            clean[key] = val
        elif key == "detail" and type(val) is str and val:
            clean[key] = val[:_MAX_WAIT_DETAIL_LEN]
        elif key == "factors" and isinstance(val, (list, tuple)):
            clean_factors = [f for f in val if type(f) is str and f in _VALID_WAIT_CODES]
            if clean_factors:
                clean[key] = clean_factors
    return clean


def _summarize_wait_events(events: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    reasons: dict[str, int] = {}
    count = 0
    last_reason: dict[str, Any] | None = None
    for ev in events:
        if ev.get("event") != "wait":
            continue
        code = ev.get("reason")
        category = ev.get("category")
        detail = ev.get("detail")
        if type(code) is not str or code not in _VALID_WAIT_CODES:
            continue
        count += 1
        reasons[code] = reasons.get(code, 0) + 1
        if type(category) is str and category in _VALID_WAIT_CATEGORIES and type(detail) is str and detail:
            raw_factors = ev.get("factors")
            clean_factors = (
                [f for f in raw_factors if type(f) is str and f in _VALID_WAIT_CODES]
                if isinstance(raw_factors, (list, tuple))
                else [code]
            )
            last_reason = {
                "code": code,
                "category": category,
                "detail": detail[:_MAX_WAIT_DETAIL_LEN],
                "factors": clean_factors or [code],
            }
    return {"eventCount": count, "reasons": reasons}, last_reason


def _returned_to_idle(events: Sequence[Mapping[str, Any]]) -> bool:
    if not events:
        return False
    last = events[-1]
    return last.get("event") == "idle" and last.get("running") == 0


def _job_timing_fields(
    idx: int,
    queued_at: Mapping[int, float],
    exec_started_at: Mapping[int, float],
    exec_finished_at: Mapping[int, float],
    executor_elapsed: float | None,
) -> dict[str, Any]:
    q_start = queued_at.get(idx)
    e_start = exec_started_at.get(idx)
    e_end = exec_finished_at.get(idx)
    queue_wait: float | None = None
    actual_run: float | None = None
    total_seconds: float | None = None
    if q_start is not None and e_start is not None:
        queue_wait = round(max(0.0, e_start - q_start), 6)
    if e_start is not None and e_end is not None:
        actual_run = round(max(0.0, e_end - e_start), 6)
    if queue_wait is not None and actual_run is not None:
        total_seconds = round(queue_wait + actual_run, 6)
    if executor_elapsed is not None:
        elapsed: float | None = round(float(executor_elapsed), 6)
        timing_source = "executor"
    elif actual_run is not None:
        elapsed = actual_run
        timing_source = "scheduler"
    else:
        elapsed = None
        timing_source = "unavailable"
    return {
        "elapsedSeconds": elapsed,
        "timingSource": timing_source,
        "queueWaitSeconds": queue_wait,
        "actualRunSeconds": actual_run,
        "totalSeconds": total_seconds,
    }


def _new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(6)}"


def _emit_json(payload: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, allow_nan=False) + "\n")


def _observe_with_coverage(scheduler_mod: ModuleType) -> tuple[Any, dict[str, Any] | None]:
    observe_details = getattr(scheduler_mod, "observe_details", None)
    if callable(observe_details):
        obs = observe_details()
        return obs.resources, _coverage_to_dict(obs.coverage)
    return scheduler_mod.observe(), None


def _waiting_hint(scheduler_mod: ModuleType, resources: Any, cfg: Mapping[str, Any]) -> int:
    demand = scheduler_mod.Demand(cpu=cfg["cpu"], memory=cfg["memoryMiB"] * _MIB)
    reserve_bytes = cfg["reserveMiB"] * _MIB
    if resources.cpu_count <= 0.0 or not math.isfinite(resources.cpu_count):
        return 1
    cpu_bound = max(1, int(math.floor(resources.cpu_count / demand.cpu + _EPS)))
    if demand.memory > 0:
        mem_avail = max(0, resources.memory_total - reserve_bytes)
        mem_bound = max(1, mem_avail // demand.memory)
    else:
        mem_bound = cpu_bound
    return max(1, min(cpu_bound, mem_bound))


def _estimate_admissions(scheduler_mod: ModuleType, resources: Any, cfg: Mapping[str, Any]) -> int:
    demand = scheduler_mod.Demand(cpu=cfg["cpu"], memory=cfg["memoryMiB"] * _MIB)
    reserve_bytes = cfg["reserveMiB"] * _MIB
    if resources.cpu_count <= 0.0 or not math.isfinite(resources.cpu_count):
        return 0
    waiting_hint = _waiting_hint(scheduler_mod, resources, cfg)
    return int(scheduler_mod.capacity(resources, demand, running=0, waiting=waiting_hint, reserve=reserve_bytes))


def _status_wait_reason(
    scheduler_mod: ModuleType,
    resources: Any,
    cfg: Mapping[str, Any],
    *,
    active_runs: int,
) -> dict[str, Any] | None:
    if active_runs > 0:
        return _queue_lock_wait_reason()
    explain_wait = getattr(scheduler_mod, "explain_wait", None)
    if not callable(explain_wait):
        return None
    demand = scheduler_mod.Demand(cpu=cfg["cpu"], memory=cfg["memoryMiB"] * _MIB)
    reserve_bytes = cfg["reserveMiB"] * _MIB
    waiting_hint = _waiting_hint(scheduler_mod, resources, cfg)
    return _wait_reason_to_dict(
        explain_wait(resources, demand, running=0, waiting=waiting_hint, reserve=reserve_bytes)
    )


def _cmd_configure(args: argparse.Namespace) -> int:
    state_dir = _state_dir()
    current, config_path = _load_config(state_dir)
    merged = _merge_cli_overrides(current, args)
    _atomic_write_json(config_path, merged)
    _emit_json({"config": merged, "configPath": str(config_path)})
    return 0


def _cmd_status(_args: argparse.Namespace) -> int:
    scheduler_mod = _import_sibling("scheduler")
    state_dir = _state_dir()
    cfg, config_path = _load_config(state_dir)
    resources, cgroup_coverage = _observe_with_coverage(scheduler_mod)
    admissions = _estimate_admissions(scheduler_mod, resources, cfg)
    active_runs = _probe_active_runs(state_dir)
    wait_reason = _status_wait_reason(scheduler_mod, resources, cfg, active_runs=active_runs)
    placement = {
        "provider": None,
        "engine": _engine_for_mode(cfg["mode"]),
        "mode": cfg["mode"],
        "effectiveMode": None,
        "isolation": "unknown",
        "network": cfg["network"],
    }
    _emit_json(
        {
            "config": cfg,
            "configPath": str(config_path),
            "stateDir": str(state_dir),
            "resources": {
                "cpuCount": resources.cpu_count,
                "memoryFreeBytes": resources.memory_free,
                "memoryTotalBytes": resources.memory_total,
                "memoryFreeMiB": round(resources.memory_free / _MIB, 2),
                "memoryTotalMiB": round(resources.memory_total / _MIB, 2),
                "cpuBusy": resources.cpu_busy,
                "memoryPressure": resources.memory_pressure,
            },
            "admissionsEstimate": admissions,
            "activeRuns": active_runs,
            "waitReason": wait_reason,
            "placement": placement,
            "cgroupCoverage": cgroup_coverage,
        }
    )
    return 0


def _cmd_run(args: argparse.Namespace, raw_command: list[str] | None) -> int:
    state_dir = _state_dir()
    base_cfg, _config_path = _load_config(state_dir)
    cfg = _merge_cli_overrides(base_cfg, args)
    workspaces = _validate_workspaces(args.workspace)
    command = _validate_command(raw_command)
    broker_argv = ["@gemini"] if args.gemini else (_parse_broker_argv(args.broker) if args.broker is not None else None)

    scheduler_mod = _import_sibling("scheduler")
    executor_mod = _import_sibling("executor")
    bridge_mod = _import_sibling("bridge") if broker_argv is not None else None
    provider = _provider_for_args(args)
    observe_details_fn = getattr(scheduler_mod, "observe_details", None)
    cgroup_coverage: dict[str, Any] | None = None
    if callable(observe_details_fn):
        try:
            cgroup_coverage = _coverage_to_dict(observe_details_fn().coverage)
        except Exception:
            cgroup_coverage = None

    run_id = _new_run_id()
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    receipt_path = state_dir / "runs" / f"{run_id}.json"
    lock_path = state_dir / "queue.lock"

    cancel = threading.Event()
    signal_received: list[int] = []

    def _on_signal(signum: int, _frame: Any) -> None:
        if not signal_received:
            signal_received.append(signum)
        cancel.set()

    prev_handlers: dict[int, Any] = {}
    can_set_signals = threading.current_thread() is threading.main_thread()
    if can_set_signals:
        for sig in (signal.SIGINT, signal.SIGTERM):
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)

    start_mono = time.monotonic()
    events: list[dict[str, Any]] = []
    events_lock = threading.Lock()
    peak_workers = 0
    queued_at: dict[int, float] = {}
    exec_started_at: dict[int, float] = {}
    exec_finished_at: dict[int, float] = {}
    timing_lock = threading.Lock()
    collected: dict[int, Any] = {}
    failed_exceptions: dict[int, str] = {}
    collected_lock = threading.Lock()
    run_error: str | None = None
    run_error_type: str | None = None
    lock_fd: int | None = None
    interrupted = False
    cancelled_on_lock = False

    def on_event(payload: Mapping[str, Any]) -> None:
        nonlocal peak_workers
        now_mono = time.monotonic()
        entry = dict(payload)
        entry["elapsedSeconds"] = round(max(0.0, now_mono - start_mono), 6)
        running_val = entry.get("running", 0)
        running_int = running_val if _is_real_int(running_val) else 0
        ev_name = entry.get("event")
        ev_idx = entry.get("index")
        with events_lock:
            if ev_name == "queued" and _is_real_int(ev_idx):
                queued_at[ev_idx] = now_mono
            if running_int > peak_workers:
                peak_workers = running_int
            events.append(entry)

    try:
        lock_fd = _acquire_queue_lock(lock_path, cancel)
        if lock_fd is None:
            interrupted = True
            cancelled_on_lock = True
        else:
            broker_fn: Callable[[str], str] | None = None
            if broker_argv is not None:
                assert bridge_mod is not None
                broker_fn = bridge_mod.model(list(broker_argv), cancel)
                if not callable(broker_fn):
                    raise WorkerCLIError("bridge.model did not return a callable", exit_code=1)

            demand = scheduler_mod.Demand(cpu=cfg["cpu"], memory=cfg["memoryMiB"] * _MIB)
            reserve_bytes = cfg["reserveMiB"] * _MIB
            indexed_jobs = list(enumerate(workspaces))

            def run_one(item: tuple[int, Path]) -> Any:
                idx, workspace = item
                exec_start = time.monotonic()
                with timing_lock:
                    exec_started_at[idx] = exec_start
                try:
                    result = executor_mod.execute(
                        workspace,
                        list(command),
                        mode=cfg["mode"],
                        image=cfg["image"],
                        cpu=cfg["cpu"],
                        memory=cfg["memoryMiB"] * _MIB,
                        cancel=cancel,
                        broker=broker_fn,
                        network=cfg["network"],
                    )
                except KeyboardInterrupt:
                    cancel.set()
                    with collected_lock:
                        failed_exceptions[idx] = "KeyboardInterrupt"
                    raise
                except Exception as exc:
                    with collected_lock:
                        failed_exceptions[idx] = type(exc).__name__
                    raise
                finally:
                    exec_end = time.monotonic()
                    with timing_lock:
                        exec_finished_at[idx] = exec_end
                with collected_lock:
                    collected[idx] = result
                return result

            scheduler_mod.schedule(
                indexed_jobs,
                run_one,
                demand,
                reserve=reserve_bytes,
                on_event=on_event,
                cancel=cancel,
            )
    except KeyboardInterrupt:
        interrupted = True
        if not signal_received:
            signal_received.append(signal.SIGINT)
        cancel.set()
        run_error_type = "KeyboardInterrupt"
    except WorkerCLIError as exc:
        run_error = exc.message
        run_error_type = type(exc).__name__
    except Exception as exc:
        run_error = f"{type(exc).__name__}: {exc}"
        run_error_type = type(exc).__name__
    finally:
        _release_queue_lock(lock_fd)
        if can_set_signals:
            for sig, handler in prev_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (OSError, ValueError):
                    pass

    elapsed_seconds = round(max(0.0, time.monotonic() - start_mono), 6)
    requested_count = len(workspaces)

    results_out: list[dict[str, Any]] = []
    receipt_jobs: list[dict[str, Any]] = []
    passed_count = 0
    failed_count = 0
    invalid_count = 0
    total_model_turns = 0
    observed_modes: set[str] = set()
    invalid_mode_seen = False
    mode_mismatch = False

    with events_lock:
        queued_snapshot = dict(queued_at)
        events_snapshot = list(events)
    with timing_lock:
        started_snapshot = dict(exec_started_at)
        finished_snapshot = dict(exec_finished_at)

    all_indices = sorted(set(collected.keys()) | set(failed_exceptions.keys()))
    for idx in all_indices:
        if idx in failed_exceptions and idx not in collected:
            exc_name = failed_exceptions[idx]
            failed_count += 1
            timing = _job_timing_fields(idx, queued_snapshot, started_snapshot, finished_snapshot, None)
            results_out.append({"index": idx, "error": exc_name, "returncode": None})
            receipt_jobs.append(
                {
                    "index": idx,
                    "status": "failed",
                    "requestedMode": cfg["mode"],
                    "mode": None,
                    "engine": None,
                    "isolation": "unknown",
                    "modeMismatch": False,
                    "returncode": None,
                    **timing,
                    "modelTurns": None,
                }
            )
            continue

        raw_res = collected[idx]
        valid, meta_err = _validate_job_result(raw_res)
        if not valid:
            invalid_count += 1
            timing = _job_timing_fields(idx, queued_snapshot, started_snapshot, finished_snapshot, None)
            if type(raw_res) is dict:
                entry = dict(raw_res)
            else:
                entry = {"valueType": type(raw_res).__name__}
            entry["index"] = idx
            entry["invalid"] = True
            entry.setdefault("error", meta_err["error"])
            results_out.append(entry)
            receipt_jobs.append(
                {
                    "index": idx,
                    "status": "invalid",
                    "requestedMode": cfg["mode"],
                    "mode": None,
                    "engine": None,
                    "isolation": "unknown",
                    "modeMismatch": False,
                    "returncode": None,
                    **timing,
                    "modelTurns": None,
                }
            )
            continue

        entry = dict(raw_res)
        entry["index"] = idx
        results_out.append(entry)

        rc = raw_res["returncode"]
        turns = raw_res["modelTurns"]
        total_model_turns += turns
        reported_mode = raw_res["mode"]
        if reported_mode in VALID_MODES:
            job_mode: str | None = reported_mode
            observed_modes.add(reported_mode)
            job_mismatch = reported_mode != cfg["mode"]
        else:
            job_mode = None
            invalid_mode_seen = True
            job_mismatch = True
        if job_mismatch:
            mode_mismatch = True
        timing = _job_timing_fields(
            idx, queued_snapshot, started_snapshot, finished_snapshot, float(raw_res["elapsedSeconds"])
        )
        if rc == 0 and not job_mismatch:
            passed_count += 1
            job_status = "passed"
        else:
            failed_count += 1
            job_status = "failed"
        receipt_jobs.append(
            {
                "index": idx,
                "status": job_status,
                "requestedMode": cfg["mode"],
                "mode": job_mode,
                "engine": _engine_for_mode(job_mode),
                "isolation": _isolation_for_mode(job_mode),
                "modeMismatch": job_mismatch,
                "returncode": rc,
                **timing,
                "modelTurns": turns,
            }
        )

    if len(observed_modes) > 1:
        effective_mode: str | None = "mixed"
    elif observed_modes == {"host"}:
        effective_mode = "host" if not invalid_mode_seen else None
    elif observed_modes == {"container"}:
        effective_mode = "container" if not invalid_mode_seen else None
    else:
        effective_mode = None

    effective_engine = _engine_for_mode(effective_mode) if effective_mode in VALID_MODES else None
    isolation = _isolation_for_mode(effective_mode) if not invalid_mode_seen else "unknown"
    placement = {
        "provider": provider,
        "engine": _engine_for_mode(cfg["mode"]),
        "effectiveEngine": effective_engine,
        "mode": cfg["mode"],
        "effectiveMode": effective_mode,
        "isolation": isolation,
        "network": cfg["network"],
        "modeMismatch": mode_mismatch,
    }

    if mode_mismatch and run_error_type is None:
        run_error_type = "ModeMismatch"
        run_error = f"Execution mode mismatch: requested {cfg['mode']}, reported {effective_mode or 'invalid'}."

    sanitized_events = [_sanitize_event_for_receipt(ev) for ev in events_snapshot]
    returned_to_idle = _returned_to_idle(sanitized_events)
    wait_summary, last_wait_reason = _summarize_wait_events(sanitized_events)
    if cancelled_on_lock and wait_summary["eventCount"] == 0:
        lock_reason = _queue_lock_wait_reason()
        wait_summary = {"eventCount": 1, "reasons": {"queue_lock_held": 1}}
        active_wait_reason: dict[str, Any] | None = lock_reason
    elif returned_to_idle and run_error_type is None:
        active_wait_reason = None
    else:
        active_wait_reason = last_wait_reason

    completed_count = len(all_indices)
    missing_count = max(0, requested_count - completed_count)
    cancelled = bool(interrupted or cancel.is_set())
    all_passed = bool(
        not cancelled
        and not mode_mismatch
        and run_error_type is None
        and requested_count > 0
        and missing_count == 0
        and invalid_count == 0
        and failed_count == 0
        and passed_count == requested_count
    )

    if all_passed:
        status = "passed"
    elif cancelled:
        status = "cancelled"
    else:
        status = "failed"

    receipt: dict[str, Any] = {
        "runId": run_id,
        "timestamp": timestamp,
        "mode": cfg["mode"],
        "network": cfg["network"],
        "cpu": cfg["cpu"],
        "memoryMiB": cfg["memoryMiB"],
        "reserveMiB": cfg["reserveMiB"],
        "brokerUsed": broker_argv is not None,
        "placement": placement,
        "cgroupCoverage": cgroup_coverage,
        "status": status,
        "cancelled": cancelled,
        "returnedToIdle": returned_to_idle,
        "waitReason": active_wait_reason,
        "waitSummary": wait_summary,
        "elapsedSeconds": elapsed_seconds,
        "peakWorkers": peak_workers,
        "requestedCount": requested_count,
        "completedCount": completed_count,
        "passedCount": passed_count,
        "failedCount": failed_count,
        "invalidCount": invalid_count,
        "missingCount": missing_count,
        "allPassed": all_passed,
        "modelTurns": total_model_turns,
        "jobs": receipt_jobs,
        "events": sanitized_events,
    }
    if run_error_type is not None:
        receipt["errorType"] = run_error_type

    _atomic_write_json(receipt_path, receipt)

    output: dict[str, Any] = {
        "results": results_out,
        "events": events_snapshot,
        "elapsedSeconds": elapsed_seconds,
        "peakWorkers": peak_workers,
        "mode": cfg["mode"],
        "placement": placement,
        "cgroupCoverage": cgroup_coverage,
        "returnedToIdle": returned_to_idle,
        "waitReason": active_wait_reason,
        "waitSummary": wait_summary,
        "runId": run_id,
        "receipt": str(receipt_path),
        "status": status,
        "cancelled": cancelled,
        "allPassed": all_passed,
    }
    if run_error is not None:
        output["error"] = run_error

    _emit_json(output)

    if all_passed:
        return 0
    if cancelled:
        if signal_received and signal_received[0] == signal.SIGTERM:
            return 143
        return 130
    return 1


def _add_config_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--mode",
        choices=sorted(VALID_MODES),
        default=None,
        help="Execution backend: host or container (default from config: host).",
    )
    parser.add_argument(
        "--image",
        default=None,
        help="Container image reference (pinned digest recommended for container mode).",
    )
    parser.add_argument(
        "--cpu",
        type=float,
        default=None,
        help="CPU cores reserved per worker (> 0, finite).",
    )
    parser.add_argument(
        "--memory-mib",
        type=int,
        default=None,
        help="Memory in MiB reserved per worker (> 0).",
    )
    parser.add_argument(
        "--reserve-mib",
        type=int,
        default=None,
        help="Memory in MiB kept free for the host (>= 0).",
    )
    parser.add_argument(
        "--network",
        choices=sorted(VALID_NETWORKS),
        default=None,
        help="Container network mode: none or slirp4netns.",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stateport workers",
        description="Configure, inspect, and run resource-bounded StatePort workers on Linux.",
        epilog=(
            "Examples:\n"
            "  stateport workers configure --mode host --cpu 1 --memory-mib 256 --reserve-mib 1024\n"
            "  stateport workers status\n"
            "  stateport workers run --workspace ./ws1 --workspace ./ws2 -- python3 script.py\n"
            "  stateport workers run --workspace ./ws1 --broker '[\"python3\",\"/path/to/broker.py\"]' -- cmd arg\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_cfg = sub.add_parser(
        "configure",
        help="Merge and persist worker defaults atomically (0600).",
        description="Update one or more persistent worker configuration defaults.",
    )
    _add_config_flags(p_cfg)

    sub.add_parser(
        "status",
        help="Show config, observed resources, admission estimate, and active run count.",
        description="Print current configuration, host/cgroup resources, admission estimate, and queue state.",
    )

    p_run = sub.add_parser(
        "run",
        help="Execute one trusted command across distinct workspaces concurrently.",
        description="Run the command after '--' once per --workspace PATH using elastic scheduling.",
        epilog=(
            "Usage:\n"
            "  stateport workers run [OPTIONS] --workspace PATH [--workspace PATH ...] "
            "[--broker '[\"argv\",...]'] -- COMMAND ARGS..."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_config_flags(p_run)
    p_run.add_argument(
        "--workspace",
        action="append",
        metavar="PATH",
        help="Workspace directory to execute in (repeat for multiple distinct workspaces).",
    )
    provider = p_run.add_mutually_exclusive_group()
    provider.add_argument("--gemini", action="store_true", help="Use the installed Linux preview’s Gemini text connection for worker prompts.")
    provider.add_argument(
        "--broker",
        metavar="JSON_ARGV",
        default=None,
        help="Host command that reads one prompt and writes one reply. Use absolute paths, e.g. '[\"python3\",\"/path/to/broker.py\"]'.",
    )
    return parser


def _split_run_argv(argv: Sequence[str]) -> tuple[list[str], list[str] | None]:
    items = list(argv)
    if items and items[0] == "run":
        try:
            sep = items.index("--", 1)
        except ValueError:
            return items, None
        return items[:sep], items[sep + 1 :]
    return items, None


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()
    parse_argv, command = _split_run_argv(raw_argv)

    try:
        args = parser.parse_args(parse_argv)
        if args.subcommand == "configure":
            return _cmd_configure(args)
        if args.subcommand == "status":
            return _cmd_status(args)
        if args.subcommand == "run":
            return _cmd_run(args, command)
        raise WorkerCLIError(f"unknown subcommand: {args.subcommand}", exit_code=2)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if type(code) is int:
            return code
        return 1
    except WorkerCLIError as exc:
        sys.stderr.write(f"error: {exc.message}\n")
        return exc.exit_code
    except KeyboardInterrupt:
        sys.stderr.write("error: cancelled\n")
        return 130
    except OSError as exc:
        sys.stderr.write(f"error: {exc.strerror or exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
