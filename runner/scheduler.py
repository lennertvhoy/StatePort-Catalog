from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import math
import os
from pathlib import Path
import threading
import time
from typing import TypeVar

__all__ = [
    "Resources",
    "Demand",
    "CgroupCoverage",
    "Observation",
    "WaitReason",
    "observe",
    "observe_details",
    "capacity",
    "explain_wait",
    "schedule",
]

T, R = TypeVar("T"), TypeVar("R")

_EPS = 1e-9
_PSI_THROTTLE, _PSI_PAUSE, _CPU_PAUSE = 0.05, 0.25, 0.95
_MIN_POLL_S, _MAX_POLL_S, _MIN_CPU_NS = 0.01, 0.20, 10_000_000
_CGROUP_ROOT = Path("/sys/fs/cgroup")


@dataclass(frozen=True)
class Resources:
    cpu_count: float
    memory_free: int
    memory_total: int
    cpu_busy: float
    memory_pressure: float


@dataclass(frozen=True)
class Demand:
    cpu: float
    memory: int


@dataclass(frozen=True)
class CgroupCoverage:
    cgroup_v2: bool
    dirs_inspected: int
    cpuset_active: bool
    cpu_quota_active: bool
    cgroup_cpu_stat_active: bool
    memory_max_active: bool
    memory_current_active: bool
    memory_stat_active: bool
    memory_pressure_active: bool
    host_meminfo_active: bool
    host_memory_pressure_active: bool
    host_cpu_source: str


@dataclass(frozen=True)
class Observation:
    resources: Resources
    coverage: CgroupCoverage


@dataclass(frozen=True)
class WaitReason:
    code: str
    category: str
    detail: str
    factors: tuple[str, ...]


def _clamp01(v: float) -> float:
    return 1.0 if not math.isfinite(v) or v >= 1.0 else (0.0 if v <= 0.0 else float(v))


def _validate(demand: Demand, reserve: int) -> None:
    if isinstance(demand.cpu, bool) or not math.isfinite(demand.cpu) or demand.cpu <= 0.0:
        raise ValueError(f"demand.cpu must be finite and > 0, got {demand.cpu!r}")
    if isinstance(demand.memory, bool) or not isinstance(demand.memory, int) or demand.memory < 0:
        raise ValueError(f"demand.memory must be an int >= 0, got {demand.memory!r}")
    if isinstance(reserve, bool) or not isinstance(reserve, int) or reserve < 0:
        raise ValueError(f"reserve must be an int >= 0, got {reserve!r}")


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii", errors="ignore")
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    raw = (_read_text(path) or "").strip()
    if not raw or raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _read_kv_ints(path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in (_read_text(path) or "").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                out[parts[0].rstrip(":")] = int(parts[1])
            except ValueError:
                pass
    return out


def _read_meminfo_detailed(path: Path = Path("/proc/meminfo")) -> tuple[int, int, bool]:
    fields = {k: v * 1024 for k, v in _read_kv_ints(path).items()}
    total = fields.get("MemTotal", 0)
    if total > 0:
        avail = fields.get("MemAvailable", fields.get("MemFree", 0) + fields.get("Buffers", 0) + fields.get("Cached", 0))
        return max(0, min(avail, total)), total, True
    try:
        page = os.sysconf("SC_PAGE_SIZE")
        total = page * os.sysconf("SC_PHYS_PAGES")
        try:
            avail = page * os.sysconf("SC_AVPHYS_PAGES")
        except (ValueError, OSError):
            avail = total
        return ((max(0, min(avail, total)), total, False) if total > 0 else (0, 0, False))
    except (ValueError, OSError):
        return 0, 0, False


def _read_meminfo(path: Path = Path("/proc/meminfo")) -> tuple[int, int]:
    avail, total, _ = _read_meminfo_detailed(path)
    return avail, total


def _read_reclaimable_file(path: Path) -> int:
    stat = _read_kv_ints(path)
    # Subtract dirty, writeback, and shmem pages so reclaimable cache is not overstated.
    return max(0, stat.get("inactive_file", 0) - stat.get("file_dirty", 0) - stat.get("file_writeback", 0) - stat.get("shmem", 0))


def _parse_cpuset(text: str | None) -> set[int] | None:
    if not text or not text.strip():
        return None
    cpus: set[int] = set()
    for tok in (t.strip() for t in text.split(",") if t.strip()):
        try:
            if "-" in tok:
                lo, hi = (int(p) for p in tok.split("-", 1))
                if 0 <= lo <= hi:
                    cpus.update(range(lo, hi + 1))
            elif (idx := int(tok)) >= 0:
                cpus.add(idx)
        except ValueError:
            return None
    return cpus or None


def _cgroup_dirs(proc_cgroup: Path = Path("/proc/self/cgroup"), root: Path = _CGROUP_ROOT) -> list[Path]:
    line = next((ln for ln in (_read_text(proc_cgroup) or "").splitlines() if ln.startswith("0::")), None)
    if line is None:
        return []
    parts = [p for p in line[3:].strip().lstrip("/").split("/") if p and p not in (".", "..")]
    cur, dirs = (root.joinpath(*parts) if parts else root), []
    while True:
        if cur.is_dir():
            dirs.append(cur)
        if cur == root or cur.parent == cur:
            return dirs
        cur = cur.parent


def _read_cgroup_limits_detailed(
    dirs: Sequence[Path], mem_free: int, mem_total: int, affinity: set[int] | None
) -> tuple[float, int, int, set[int] | None, list[tuple[Path, float]], dict[str, bool]]:
    cpus = set(affinity) if affinity is not None else None
    eff_quota: float | None = None
    quotas: list[tuple[Path, float]] = []
    coverage = {
        "cpuset_active": False,
        "cpu_quota_active": False,
        "memory_max_active": False,
        "memory_current_active": False,
        "memory_stat_active": False,
    }
    # Walk root -> child so each cgroup quota is capped by tighter ancestor quotas.
    for cdir in reversed(dirs):
        if (cpuset := _parse_cpuset(_read_text(cdir / "cpuset.cpus.effective"))) is not None:
            coverage["cpuset_active"] = True
            cpus = cpuset if cpus is None else (cpus & cpuset)
        parts = (_read_text(cdir / "cpu.max") or "").split()
        if len(parts) >= 2 and parts[0] != "max":
            try:
                quota, period = int(parts[0]), int(parts[1])
            except ValueError:
                quota = period = 0
            if quota > 0 and period > 0:
                coverage["cpu_quota_active"] = True
                ratio = quota / period
                eff_quota = ratio if eff_quota is None else min(eff_quota, ratio)
                quotas.append((cdir, eff_quota))
        limit = _read_int(cdir / "memory.max")
        if limit is not None and limit >= 0:
            coverage["memory_max_active"] = True
            mem_total = min(mem_total, limit)
            cur = _read_int(cdir / "memory.current")
            if cur is not None:
                coverage["memory_current_active"] = True
                stat_text = _read_text(cdir / "memory.stat")
                if stat_text is not None:
                    coverage["memory_stat_active"] = True
                eff_used = max(0, cur - min(cur, _read_reclaimable_file(cdir / "memory.stat")))
                mem_free = min(mem_free, max(0, limit - eff_used))
    base_cpus = float(len(cpus)) if cpus is not None else float(os.cpu_count() or 1)
    eff_cpus = min(base_cpus, eff_quota) if eff_quota is not None else base_cpus
    return eff_cpus, max(0, min(mem_free, mem_total)), mem_total, cpus, quotas, coverage


def _read_cgroup_limits(
    dirs: Sequence[Path], mem_free: int, mem_total: int, affinity: set[int] | None
) -> tuple[float, int, int, set[int] | None, list[tuple[Path, float]]]:
    eff_cpus, mfree, mtotal, cpus, quotas, _ = _read_cgroup_limits_detailed(dirs, mem_free, mem_total, affinity)
    return eff_cpus, mfree, mtotal, cpus, quotas


def _read_psi_file_detailed(path: Path) -> tuple[float, bool]:
    text = _read_text(path)
    if text is None:
        return 0.0, False
    pressure = 0.0
    parsed_any = False
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0] in ("some", "full"):
            for tok in parts[1:]:
                if tok.startswith("avg10="):
                    try:
                        pressure = max(pressure, float(tok[6:]) / 100.0)
                        parsed_any = True
                    except ValueError:
                        pass
    return _clamp01(pressure), parsed_any


def _read_psi_file(path: Path) -> float:
    pressure, _ = _read_psi_file_detailed(path)
    return pressure


def _read_memory_pressure_detailed(
    dirs: Sequence[Path], host_psi: Path = Path("/proc/pressure/memory")
) -> tuple[float, bool, bool]:
    host_val, host_ok = _read_psi_file_detailed(host_psi)
    cg_ok = False
    max_val = host_val
    for d in dirs:
        val, ok = _read_psi_file_detailed(d / "memory.pressure")
        if ok:
            cg_ok = True
        if val > max_val:
            max_val = val
    return _clamp01(max_val), cg_ok, host_ok


def _read_memory_pressure(dirs: Sequence[Path], host_psi: Path = Path("/proc/pressure/memory")) -> float:
    val, _, _ = _read_memory_pressure_detailed(dirs, host_psi)
    return val


def _parse_proc_stat(text: str, allowed_cpus: set[int] | None) -> tuple[frozenset[int] | None, int, int] | None:
    def parse_line(fields: list[str]) -> tuple[int, int] | None:
        if len(fields) < 5:
            return None
        try:
            # First 8 columns only; guest and guest_nice are already included in user and nice.
            nums = [int(v) for v in fields[1:9]]
        except ValueError:
            return None
        return sum(nums), nums[3] + (nums[4] if len(nums) > 4 else 0)

    lines = [ln.split() for ln in text.splitlines() if ln.startswith("cpu")]
    if allowed_cpus:
        matched: set[int] = set()
        total = idle = 0
        for fields in lines:
            if fields[0].startswith("cpu") and fields[0][3:].isdigit() and (idx := int(fields[0][3:])) in allowed_cpus:
                if (parsed := parse_line(fields)) is not None:
                    matched.add(idx)
                    total += parsed[0]
                    idle += parsed[1]
        if matched:
            return frozenset(matched), total, idle
    agg = next((fields for fields in lines if fields and fields[0] == "cpu"), None)
    if agg is not None and (parsed := parse_line(agg)) is not None:
        return None, parsed[0], parsed[1]
    return None


class _CpuTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._prev_stat: tuple[frozenset[int] | None, int, int] | None = None
        self._last_host: float | None = None
        self._cg_prev: dict[Path, tuple[int, int, float]] = {}

    def sample(self, allowed_cpus: set[int] | None, cpu_count: float, quotas: Sequence[tuple[Path, float]]) -> float:
        with self._lock:
            return _clamp01(max(self._host(allowed_cpus, cpu_count), self._cgroup(quotas)))

    def sample_detailed(
        self, allowed_cpus: set[int] | None, cpu_count: float, quotas: Sequence[tuple[Path, float]]
    ) -> tuple[float, str, bool]:
        with self._lock:
            host_busy, host_source = self._host_detailed(allowed_cpus, cpu_count)
            cg_busy, cg_active = self._cgroup_detailed(quotas)
            return _clamp01(max(host_busy, cg_busy)), host_source, cg_active

    def _host_detailed(
        self,
        allowed_cpus: set[int] | None,
        cpu_count: float,
        stat_path: Path = Path("/proc/stat"),
        loadavg_path: Path = Path("/proc/loadavg"),
    ) -> tuple[float, str]:
        text = _read_text(stat_path)
        if text and (cur := _parse_proc_stat(text, allowed_cpus)) is not None and cur[1] > 0:
            key, total, idle = cur
            prev, self._prev_stat = self._prev_stat, cur
            if prev is not None and prev[0] == key:
                if total > prev[1]:
                    d_total = total - prev[1]
                    d_idle = max(0, min(d_total, idle - prev[2]))
                    self._last_host = _clamp01(1.0 - d_idle / d_total)
                    return self._last_host, "proc_stat"
                if self._last_host is not None:
                    self._prev_stat = prev
                    return self._last_host, "proc_stat"
        try:
            load1 = float((_read_text(loadavg_path) or "").split()[0])
            return _clamp01(load1 / max(cpu_count, float(os.cpu_count() or 1), 1.0)), "loadavg"
        except (ValueError, IndexError):
            return self._last_host or 0.0, ("proc_stat" if self._last_host is not None else "unavailable")

    def _host(
        self,
        allowed_cpus: set[int] | None,
        cpu_count: float,
        stat_path: Path = Path("/proc/stat"),
        loadavg_path: Path = Path("/proc/loadavg"),
    ) -> float:
        busy, _ = self._host_detailed(allowed_cpus, cpu_count, stat_path=stat_path, loadavg_path=loadavg_path)
        return busy

    def _cgroup_detailed(self, quotas: Sequence[tuple[Path, float]]) -> tuple[float, bool]:
        if not quotas:
            return 0.0, False
        now_ns, max_busy = time.monotonic_ns(), 0.0
        cg_active = False
        for cdir, quota in quotas:
            if quota <= 0.0:
                continue
            usage = _read_kv_ints(cdir / "cpu.stat").get("usage_usec")
            if usage is None:
                continue
            cg_active = True
            prev = self._cg_prev.get(cdir)
            if prev is None:
                self._cg_prev[cdir] = (now_ns, usage, 0.0)
                continue
            if now_ns - prev[0] < _MIN_CPU_NS:
                max_busy = max(max_busy, prev[2])
                continue
            busy = _clamp01((max(0, usage - prev[1]) * 1000.0) / ((now_ns - prev[0]) * quota))
            self._cg_prev[cdir] = (now_ns, usage, busy)
            max_busy = max(max_busy, busy)
        return max_busy, cg_active

    def _cgroup(self, quotas: Sequence[tuple[Path, float]]) -> float:
        busy, _ = self._cgroup_detailed(quotas)
        return busy


_CPU_TRACKER = _CpuTracker()


def observe_details() -> Observation:
    mem_free, mem_total, host_meminfo_ok = _read_meminfo_detailed()
    affinity = set(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None
    dirs = _cgroup_dirs()
    cpu_count, mem_free, mem_total, allowed_cpus, quotas, cg_cov = _read_cgroup_limits_detailed(
        dirs, mem_free, mem_total, affinity
    )
    cpu_busy, host_cpu_source, cg_cpu_stat_ok = _CPU_TRACKER.sample_detailed(allowed_cpus, cpu_count, quotas)
    pressure, cg_psi_ok, host_psi_ok = _read_memory_pressure_detailed(dirs)
    resources = Resources(cpu_count, mem_free, mem_total, cpu_busy, pressure)
    coverage = CgroupCoverage(
        cgroup_v2=bool(dirs),
        dirs_inspected=len(dirs),
        cpuset_active=cg_cov["cpuset_active"],
        cpu_quota_active=cg_cov["cpu_quota_active"],
        cgroup_cpu_stat_active=cg_cpu_stat_ok,
        memory_max_active=cg_cov["memory_max_active"],
        memory_current_active=cg_cov["memory_current_active"],
        memory_stat_active=cg_cov["memory_stat_active"],
        memory_pressure_active=cg_psi_ok,
        host_meminfo_active=host_meminfo_ok,
        host_memory_pressure_active=host_psi_ok,
        host_cpu_source=host_cpu_source,
    )
    return Observation(resources=resources, coverage=coverage)


def observe() -> Resources:
    return observe_details().resources


def _infeasible_code_and_reason(res: Resources, demand: Demand, reserve: int) -> tuple[str, str] | None:
    if not math.isfinite(res.cpu_count) or res.cpu_count <= 0.0:
        return "infeasible_cpu", f"invalid machine cpu_count={res.cpu_count!r}"
    if demand.cpu > res.cpu_count + _EPS:
        return "infeasible_cpu", f"job demands {demand.cpu} CPU cores, exceeding available {res.cpu_count}"
    if reserve > res.memory_total:
        return "infeasible_reserve", f"reserve {reserve} bytes exceeds total memory {res.memory_total} bytes"
    if demand.memory + reserve > res.memory_total:
        return "infeasible_memory", f"job demands {demand.memory} bytes plus reserve {reserve} bytes, exceeding total memory {res.memory_total} bytes"
    return None


def _infeasible_reason(res: Resources, demand: Demand, reserve: int) -> str | None:
    item = _infeasible_code_and_reason(res, demand, reserve)
    return item[1] if item is not None else None


def explain_wait(
    resources: Resources,
    demand: Demand,
    *,
    running: int,
    waiting: int,
    reserve: int,
    startup_reserved_memory: int = 0,
) -> WaitReason | None:
    _validate(demand, reserve)
    if running < 0 or waiting < 0:
        raise ValueError("running and waiting must be >= 0")
    if isinstance(startup_reserved_memory, bool) or not isinstance(startup_reserved_memory, int) or startup_reserved_memory < 0:
        raise ValueError(f"startup_reserved_memory must be an int >= 0, got {startup_reserved_memory!r}")
    if waiting == 0:
        return None
    infeasible = _infeasible_code_and_reason(resources, demand, reserve)
    if infeasible is not None:
        code, detail = infeasible
        return WaitReason(code=code, category="infeasible", detail=detail, factors=(code,))

    cpu_busy, pressure = _clamp01(resources.cpu_busy), _clamp01(resources.memory_pressure)
    cpu_total = max(0, int(math.floor(resources.cpu_count / demand.cpu + _EPS)))
    cpu_free = max(0, int(math.floor(resources.cpu_count * (1.0 - cpu_busy) / demand.cpu + _EPS)))
    cpu_limit = min(cpu_free, max(0, cpu_total - running))
    if demand.memory == 0:
        mem_free_slots = waiting
        mem_total_slots = waiting + running
        mem_limit = waiting
    else:
        mem_free_avail = max(0, resources.memory_free - reserve)
        mem_total_avail = max(0, resources.memory_total - reserve)
        mem_free_slots = mem_free_avail // demand.memory
        mem_total_slots = mem_total_avail // demand.memory
        mem_limit = min(mem_free_slots, max(0, mem_total_slots - running))

    factors: list[str] = []
    if cpu_busy >= _CPU_PAUSE:
        factors.append("cpu_busy_pause")
    if pressure >= _PSI_PAUSE:
        factors.append("memory_pressure_pause")
    if demand.memory > 0 and mem_free_slots <= 0:
        raw_free_slots = max(0, resources.memory_free + startup_reserved_memory - reserve) // demand.memory
        if startup_reserved_memory > 0 and raw_free_slots > 0:
            factors.append("memory_startup_reservation")
        else:
            factors.append("memory_reserve")
    if demand.memory > 0 and mem_total_slots - running <= 0:
        factors.append("memory_slots_exhausted")
    if cpu_total - running <= 0:
        factors.append("cpu_slots_exhausted")
    elif running > 0 and cpu_limit <= 0:
        factors.append("cpu_busy_limit")

    if "cpu_busy_pause" in factors:
        return WaitReason(
            code="cpu_busy_pause",
            category="cpu",
            detail=f"Paused because CPU busy ({cpu_busy:.0%}) is at or above {_CPU_PAUSE:.0%}.",
            factors=tuple(factors),
        )
    if "memory_pressure_pause" in factors:
        return WaitReason(
            code="memory_pressure_pause",
            category="memory",
            detail=f"Paused because memory pressure ({pressure:.0%}) is at or above {_PSI_PAUSE:.0%}.",
            factors=tuple(factors),
        )

    allowed = capacity(resources, demand, running=running, waiting=waiting, reserve=reserve)
    if allowed > 0:
        raw_allowed = 1 if (running == 0 and cpu_limit == 0) else min(waiting, cpu_limit, mem_limit)
        if pressure > _PSI_THROTTLE and allowed < raw_allowed:
            return WaitReason(
                code="memory_pressure_throttle",
                category="memory",
                detail=f"Throttled to {allowed} admission(s) because memory pressure ({pressure:.0%}) exceeds {_PSI_THROTTLE:.0%}.",
                factors=("memory_pressure_throttle",),
            )
        return None

    if pressure > _PSI_THROTTLE and running > 0 and cpu_limit > 0 and mem_limit > 0:
        factors.append("memory_pressure_throttle")
        return WaitReason(
            code="memory_pressure_throttle",
            category="memory",
            detail=f"Throttled because memory pressure ({pressure:.0%}) exceeds {_PSI_THROTTLE:.0%} while {running} worker(s) run.",
            factors=tuple(factors),
        )
    if "memory_reserve" in factors:
        return WaitReason(
            code="memory_reserve",
            category="memory",
            detail=f"Waiting for free memory above reserve ({resources.memory_free} bytes free, {reserve} reserve, {demand.memory} per worker).",
            factors=tuple(factors),
        )
    if "memory_startup_reservation" in factors:
        return WaitReason(
            code="memory_startup_reservation",
            category="memory",
            detail=f"Waiting for startup memory accounting ({running} running, {startup_reserved_memory} bytes reserved for starting workers).",
            factors=tuple(factors),
        )
    if "memory_slots_exhausted" in factors:
        return WaitReason(
            code="memory_slots_exhausted",
            category="memory",
            detail=f"Waiting for memory slot ({running} running, {max(0, resources.memory_total - reserve)} bytes allocatable above reserve, {demand.memory} per worker).",
            factors=tuple(factors),
        )
    if "cpu_slots_exhausted" in factors:
        return WaitReason(
            code="cpu_slots_exhausted",
            category="cpu",
            detail=f"Waiting for CPU core slot ({running} running, {resources.cpu_count:g} core(s) available, {demand.cpu:g} per worker).",
            factors=tuple(factors),
        )
    if "cpu_busy_limit" in factors:
        return WaitReason(
            code="cpu_busy_limit",
            category="cpu",
            detail=f"Waiting for CPU headroom (CPU busy {cpu_busy:.0%}, {running} running, {resources.cpu_count:g} core(s) available).",
            factors=tuple(factors),
        )
    return None


def capacity(resources: Resources, demand: Demand, *, running: int, waiting: int, reserve: int) -> int:
    _validate(demand, reserve)
    if running < 0 or waiting < 0:
        raise ValueError("running and waiting must be >= 0")
    if waiting == 0 or _infeasible_reason(resources, demand, reserve) is not None:
        return 0
    cpu_busy, pressure = _clamp01(resources.cpu_busy), _clamp01(resources.memory_pressure)
    if cpu_busy >= _CPU_PAUSE or pressure >= _PSI_PAUSE:
        return 0
    cpu_total = max(0, int(math.floor(resources.cpu_count / demand.cpu + _EPS)))
    cpu_free = max(0, int(math.floor(resources.cpu_count * (1.0 - cpu_busy) / demand.cpu + _EPS)))
    cpu_limit = min(cpu_free, max(0, cpu_total - running))
    if demand.memory == 0:
        mem_limit = waiting
    else:
        mem_free = max(0, resources.memory_free - reserve)
        mem_total = max(0, resources.memory_total - reserve)
        mem_limit = min(mem_free // demand.memory, max(0, mem_total // demand.memory - running))
    if mem_limit <= 0 or cpu_total - running <= 0:
        return 0
    # Avoid starving a single job when idle under fractional CPU load or moderate PSI below pause.
    if running == 0 and cpu_limit == 0:
        return 1
    allowed = min(waiting, cpu_limit, mem_limit)
    if allowed <= 0:
        return 0
    if pressure > _PSI_THROTTLE:
        scale = (_PSI_PAUSE - pressure) / (_PSI_PAUSE - _PSI_THROTTLE)
        throttled = int(math.floor(allowed * scale + _EPS))
        allowed = 1 if throttled == 0 and running == 0 else throttled
    return max(0, allowed)


def schedule(
    jobs: Sequence[T],
    execute: Callable[[T], R],
    demand: Demand,
    *,
    reserve: int,
    sample: Callable[[], Resources] = observe,
    on_event: Callable[[dict[str, object]], None] | None = None,
    cancel: threading.Event | None = None,
) -> list[R]:
    _validate(demand, reserve)
    items, total = list(jobs), len(jobs)

    def emit(event: str, *, running: int, waiting: int, index: int | None = None, extra: dict[str, object] | None = None) -> None:
        if on_event is not None:
            payload: dict[str, object] = {"event": event, "running": running, "waiting": waiting}
            if index is not None:
                payload["index"] = index
            if extra:
                payload.update(extra)
            on_event(payload)

    if total == 0:
        emit("idle", running=0, waiting=0)
        return []
    queued_at = time.monotonic()
    for idx in range(total):
        emit("queued", index=idx, running=0, waiting=total)

    cond, threads = threading.Condition(), {}
    completed: list[tuple[int, R | None, BaseException | None, float, float]] = []
    results: dict[int, R] = {}
    next_idx = running = 0
    stopping = checked_initial = False
    first_error: BaseException | None = None
    baseline_used: int | None = None
    backoff = _MIN_POLL_S
    last_wait_key: tuple[str, int, int, int] | None = None

    def run_job(index: int, job: T) -> None:
        value: R | None = None
        err: BaseException | None = None
        job_start = time.monotonic()
        try:
            value = execute(job)
        except BaseException as exc:  # noqa: BLE001 - fail-fast propagates original error
            err = exc
        finally:
            job_end = time.monotonic()
            with cond:
                completed.append((index, value, err, job_start, job_end))
                cond.notify()

    def drain_completed() -> None:
        nonlocal running, stopping, first_error, backoff
        while True:
            with cond:
                if not completed:
                    return
                batch, completed[:] = list(completed), []
            for index, value, err, job_start, job_end in batch:
                if (thread := threads.pop(index, None)) is not None and thread.ident is not None:
                    thread.join()
                running -= 1
                backoff = _MIN_POLL_S
                timing = {
                    "queueWaitSeconds": round(max(0.0, job_start - queued_at), 6),
                    "runSeconds": round(max(0.0, job_end - job_start), 6),
                }
                if err is not None:
                    first_error = err if first_error is None else first_error
                    stopping = True
                    emit("failed", index=index, running=running, waiting=total - next_idx, extra=timing)
                else:
                    results[index] = value  # type: ignore[assignment]
                    emit("finish", index=index, running=running, waiting=total - next_idx, extra=timing)

    try:
        while True:
            drain_completed()
            if cancel is not None and cancel.is_set():
                stopping = True
            waiting = total - next_idx
            if stopping or waiting == 0:
                if running == 0:
                    break
                with cond:
                    if not completed:
                        cond.wait(timeout=_MAX_POLL_S)
                continue

            res = sample()
            infeasible = _infeasible_code_and_reason(res, demand, reserve)
            if infeasible is not None and (not checked_initial or running == 0):
                code, reason = infeasible
                emit(
                    "wait",
                    index=next_idx,
                    running=running,
                    waiting=waiting,
                    extra={"reason": code, "category": "infeasible", "detail": reason, "factors": [code]},
                )
                raise ValueError(reason)
            checked_initial = True

            # Deduct only unobserved startup memory to avoid double counting or batch flood.
            used = max(0, res.memory_total - res.memory_free)
            if running == 0 or baseline_used is None or used < baseline_used:
                baseline_used = used
            unaccounted = max(0, running * demand.memory - (used - baseline_used))
            eff_res = Resources(res.cpu_count, max(0, res.memory_free - unaccounted), res.memory_total, res.cpu_busy, res.memory_pressure)

            started_any = False
            for _ in range(capacity(eff_res, demand, running=running, waiting=waiting, reserve=reserve)):
                if cancel is not None and cancel.is_set():
                    stopping = True
                    break
                idx = next_idx
                thread = threading.Thread(target=run_job, args=(idx, items[idx]), name=f"stateport-job-{idx}")
                try:
                    thread.start()
                except Exception as exc:
                    if thread.ident is not None:
                        threads[idx] = thread
                        next_idx += 1
                        running += 1
                    first_error = exc if first_error is None else first_error
                    stopping = True
                    break
                started_mono = time.monotonic()
                threads[idx] = thread
                next_idx += 1
                running += 1
                started_any = True
                last_wait_key = None
                emit(
                    "start",
                    index=idx,
                    running=running,
                    waiting=total - next_idx,
                    extra={"queueWaitSeconds": round(max(0.0, started_mono - queued_at), 6)},
                )

            if started_any:
                backoff = _MIN_POLL_S
                if total - next_idx == 0:
                    continue
            elif not stopping and not (cancel is not None and cancel.is_set()) and (total - next_idx) > 0:
                wr = explain_wait(
                    eff_res,
                    demand,
                    running=running,
                    waiting=total - next_idx,
                    reserve=reserve,
                    startup_reserved_memory=unaccounted,
                )
                if wr is not None:
                    wait_key = (wr.code, running, total - next_idx, next_idx)
                    if wait_key != last_wait_key:
                        last_wait_key = wait_key
                        emit(
                            "wait",
                            index=next_idx,
                            running=running,
                            waiting=total - next_idx,
                            extra={
                                "reason": wr.code,
                                "category": wr.category,
                                "detail": wr.detail,
                                "factors": list(wr.factors),
                            },
                        )
            with cond:
                if not completed and not (cancel is not None and cancel.is_set()):
                    cond.wait(timeout=backoff)
            if not started_any:
                backoff = min(_MAX_POLL_S, backoff * 2.0)
    finally:
        # Never return or raise with live worker threads; skip unstarted threads so join cannot mask errors.
        for thread in list(threads.values()):
            if thread.ident is not None:
                thread.join()

    emit("idle", running=0, waiting=total - next_idx)
    if first_error is not None:
        raise first_error
    return [results[i] for i in sorted(results)]
