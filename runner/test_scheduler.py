from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
import tempfile
import threading
import time
import unittest

import scheduler
from scheduler import Demand, Resources, capacity, observe, schedule

GIB = 1024**3


def _res(
    *,
    cpu_count: float = 8.0,
    memory_free: int = 16 * GIB,
    memory_total: int = 16 * GIB,
    cpu_busy: float = 0.0,
    memory_pressure: float = 0.0,
) -> Resources:
    return Resources(
        cpu_count=cpu_count,
        memory_free=memory_free,
        memory_total=memory_total,
        cpu_busy=cpu_busy,
        memory_pressure=memory_pressure,
    )


class DataclassAndValidationTests(unittest.TestCase):
    def test_frozen_dataclasses(self) -> None:
        r = _res()
        d = Demand(cpu=1.0, memory=GIB)
        with self.assertRaises(FrozenInstanceError):
            r.cpu_count = 2.0  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            d.memory = 0  # type: ignore[misc]

    def test_validation_errors(self) -> None:
        r = _res()
        for bad_demand in (
            Demand(cpu=0.0, memory=GIB),
            Demand(cpu=-1.0, memory=GIB),
            Demand(cpu=float("nan"), memory=GIB),
            Demand(cpu=float("inf"), memory=GIB),
            Demand(cpu=1.0, memory=-1),
        ):
            with self.assertRaises(ValueError):
                capacity(r, bad_demand, running=0, waiting=1, reserve=0)
        with self.assertRaises(ValueError):
            capacity(r, Demand(cpu=1.0, memory=GIB), running=0, waiting=1, reserve=-1)
        with self.assertRaises(ValueError):
            capacity(r, Demand(cpu=1.0, memory=GIB), running=-1, waiting=1, reserve=0)
        with self.assertRaises(ValueError):
            capacity(r, Demand(cpu=1.0, memory=GIB), running=0, waiting=-1, reserve=0)


class CapacityMathTests(unittest.TestCase):
    def test_cpu_memory_waiting_and_float_floor(self) -> None:
        self.assertEqual(capacity(_res(), Demand(1.0, GIB), running=0, waiting=0, reserve=0), 0)
        # Bound by waiting
        self.assertEqual(capacity(_res(cpu_count=8), Demand(1.0, GIB), running=0, waiting=3, reserve=0), 3)
        # Bound by memory minus reserve
        self.assertEqual(
            capacity(_res(cpu_count=16, memory_free=10 * GIB, memory_total=16 * GIB), Demand(1.0, 2 * GIB), running=0, waiting=20, reserve=3 * GIB),
            3,
        )
        # Zero memory demand still bounded by CPU
        self.assertEqual(capacity(_res(cpu_count=5.0, memory_free=0, memory_total=0), Demand(1.0, 0), running=0, waiting=10, reserve=0), 5)
        # Fractional CPU avoids floating-point 2.9999999996 truncation
        self.assertEqual(capacity(_res(cpu_count=0.6, memory_free=GIB, memory_total=GIB), Demand(0.2, 0), running=0, waiting=10, reserve=0), 3)

    def test_no_hidden_job_count_cap(self) -> None:
        r = _res(cpu_count=64.0, memory_free=128 * GIB, memory_total=128 * GIB)
        self.assertEqual(capacity(r, Demand(1.0, GIB), running=0, waiting=100, reserve=0), 64)

    def test_no_double_counting_and_no_startup_flood(self) -> None:
        # 4 running jobs already occupy 4/8 cores (cpu_busy=0.5) and 8/16 GiB (memory_free=8 GiB).
        r_active = _res(cpu_count=8.0, memory_free=8 * GIB, memory_total=16 * GIB, cpu_busy=0.5)
        self.assertEqual(capacity(r_active, Demand(1.0, 2 * GIB), running=4, waiting=10, reserve=2 * GIB), 3)
        # Startup: 6 jobs started, busy/free still unchanged -> total ceiling caps at 8 - 6 = 2 (CPU) and 7 - 6 = 1 (mem).
        r_startup = _res(cpu_count=8.0, memory_free=16 * GIB, memory_total=16 * GIB, cpu_busy=0.0)
        self.assertEqual(capacity(r_startup, Demand(1.0, 2 * GIB), running=6, waiting=10, reserve=2 * GIB), 1)

    def test_pressure_and_high_cpu_throttling(self) -> None:
        d = Demand(1.0, GIB)
        self.assertEqual(capacity(_res(memory_pressure=0.05), d, running=0, waiting=10, reserve=0), 8)
        self.assertEqual(capacity(_res(memory_pressure=0.10), d, running=0, waiting=10, reserve=0), 6)
        self.assertEqual(capacity(_res(memory_pressure=0.15), d, running=0, waiting=10, reserve=0), 4)
        self.assertEqual(capacity(_res(memory_pressure=0.20), d, running=0, waiting=10, reserve=0), 2)
        self.assertEqual(capacity(_res(memory_pressure=0.24), d, running=0, waiting=10, reserve=0), 1)
        self.assertEqual(capacity(_res(memory_pressure=0.24), d, running=1, waiting=10, reserve=0), 0)
        self.assertEqual(capacity(_res(memory_pressure=0.25), d, running=0, waiting=10, reserve=0), 0)
        self.assertEqual(capacity(_res(memory_pressure=0.60), d, running=0, waiting=10, reserve=0), 0)
        # High CPU utilization reduces starts and pauses at >= 0.95
        self.assertEqual(capacity(_res(cpu_count=8.0, cpu_busy=0.75), d, running=0, waiting=10, reserve=0), 2)
        self.assertEqual(capacity(_res(cpu_count=16.0, cpu_busy=0.95), Demand(0.25, 0), running=0, waiting=10, reserve=0), 0)

    def test_single_core_fractional_background_cpu_does_not_stall(self) -> None:
        d = Demand(1.0, GIB)
        # Fits physically, free memory permits, below CPU/PSI pause thresholds -> allow 1 when idle.
        one_core = _res(cpu_count=1.0, memory_free=4 * GIB, memory_total=4 * GIB, cpu_busy=0.05)
        self.assertEqual(capacity(one_core, d, running=0, waiting=3, reserve=GIB), 1)
        self.assertEqual(capacity(one_core, d, running=1, waiting=2, reserve=GIB), 0)
        # Still blocked at CPU/PSI pause thresholds or when memory minus reserve is short.
        self.assertEqual(capacity(_res(cpu_count=1.0, cpu_busy=0.95), d, running=0, waiting=1, reserve=0), 0)
        self.assertEqual(capacity(_res(cpu_count=1.0, cpu_busy=0.05, memory_pressure=0.25), d, running=0, waiting=1, reserve=0), 0)
        self.assertEqual(capacity(_res(cpu_count=1.0, cpu_busy=0.05, memory_free=GIB, memory_total=4 * GIB), d, running=0, waiting=1, reserve=GIB), 0)
        # Below pause thresholds with moderate PSI still gives 1 idle job a chance, never when running > 0.
        self.assertEqual(capacity(_res(cpu_count=1.0, cpu_busy=0.80, memory_pressure=0.23), d, running=0, waiting=1, reserve=0), 1)
        self.assertEqual(capacity(_res(cpu_count=4.0, cpu_busy=0.80, memory_pressure=0.0), d, running=1, waiting=3, reserve=0), 0)
        # Also verify end-to-end schedule() completes instead of stalling forever.
        out = schedule([1, 2], lambda x: x * 3, d, reserve=GIB, sample=lambda: one_core)
        self.assertEqual(out, [3, 6])

    def test_infeasible_returns_zero(self) -> None:
        self.assertEqual(capacity(_res(cpu_count=2.0), Demand(4.0, GIB), running=0, waiting=1, reserve=0), 0)
        self.assertEqual(capacity(_res(memory_total=4 * GIB, memory_free=4 * GIB), Demand(1.0, 3 * GIB), running=0, waiting=1, reserve=2 * GIB), 0)


class ObservationHelperTests(unittest.TestCase):
    def test_cgroup_v2_ancestors_meminfo_and_psi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cgroup"
            parent = root / "user.slice"
            child = parent / "app.scope"
            child.mkdir(parents=True)

            # Parent has tighter memory headroom (8 GiB max, 6 GiB current -> 2 GiB free)
            # and tighter CPU quota (3.0 cores) than child.
            (parent / "memory.max").write_text(str(8 * GIB))
            (parent / "memory.current").write_text(str(6 * GIB))
            (parent / "cpu.max").write_text("300000 100000")
            (parent / "cpuset.cpus.effective").write_text("0-5")
            (parent / "memory.pressure").write_text("some avg10=12.50 avg60=1.00 total=10\n")

            (child / "memory.max").write_text("max")
            (child / "cpu.max").write_text("400000 100000")
            (child / "cpuset.cpus.effective").write_text("2-7")
            (child / "memory.pressure").write_text("some avg10=3.00 avg60=0.00 total=5\n")

            proc_cg = Path(tmp) / "self_cgroup"
            proc_cg.write_text("0::/user.slice/app.scope\n")
            dirs = scheduler._cgroup_dirs(proc_cg, root)
            self.assertEqual(dirs, [child, parent, root])

            cpus, mfree, mtotal, allowed_cpus, quotas = scheduler._read_cgroup_limits(
                dirs, mem_free=12 * GIB, mem_total=16 * GIB, affinity={0, 1, 2, 3, 4}
            )
            # Affinity {0..4} & child {2..7} & parent {0..5} = {2,3,4} -> 3 cores, quota 3.0
            self.assertAlmostEqual(cpus, 3.0)
            self.assertEqual(allowed_cpus, {2, 3, 4})
            self.assertEqual(mtotal, 8 * GIB)
            self.assertEqual(mfree, 2 * GIB)
            # Both ancestor and child quotas are retained, each capped by tighter ancestors.
            self.assertEqual(quotas, [(parent, 3.0), (child, 3.0)])

            host_psi = Path(tmp) / "psi_mem"
            host_psi.write_text("some avg10=4.00 avg60=0.00 total=1\nfull avg10=1.00 total=0\n")
            self.assertAlmostEqual(scheduler._read_memory_pressure(dirs, host_psi), 0.125)

            meminfo = Path(tmp) / "meminfo"
            meminfo.write_text("MemTotal: 16384 kB\nMemFree: 2048 kB\nBuffers: 1024 kB\nCached: 3072 kB\n")
            avail, total = scheduler._read_meminfo(meminfo)
            self.assertEqual(total, 16384 * 1024)
            self.assertEqual(avail, 6144 * 1024)

    def test_reclaimable_inactive_file_in_ancestor_headroom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cgroup"
            parent = root / "user.slice"
            child = parent / "app.scope"
            child.mkdir(parents=True)

            # Parent is near memory.max (7/8 GiB used), but has 4 GiB inactive_file
            # with 0.5 GiB dirty, 0.25 GiB writeback, and 0.25 GiB shmem -> 3 GiB reclaimable.
            (parent / "memory.max").write_text(str(8 * GIB))
            (parent / "memory.current").write_text(str(7 * GIB))
            (parent / "memory.stat").write_text(
                f"inactive_file {4 * GIB}\n"
                f"file_dirty {GIB // 2}\n"
                f"file_writeback {GIB // 4}\n"
                f"shmem {GIB // 4}\n"
            )
            # Child has no tighter limit.
            (child / "memory.max").write_text("max")

            cpus, mfree, mtotal, _, _ = scheduler._read_cgroup_limits(
                [child, parent, root], mem_free=12 * GIB, mem_total=16 * GIB, affinity={0, 1}
            )
            self.assertAlmostEqual(cpus, 2.0)
            self.assertEqual(mtotal, 8 * GIB)
            self.assertEqual(mfree, 4 * GIB)

            # If dirty+shmem exceed inactive_file, reclaimable floors at 0 (no overcommit).
            (parent / "memory.stat").write_text(f"inactive_file {GIB}\nshmem {2 * GIB}\n")
            _, mfree_safe, _, _, _ = scheduler._read_cgroup_limits(
                [child, parent, root], mem_free=12 * GIB, mem_total=16 * GIB, affinity={0, 1}
            )
            self.assertEqual(mfree_safe, GIB)

    def test_proc_stat_affinity_filtering_and_no_guest_double_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stat = Path(tmp) / "stat"
            loadavg = Path(tmp) / "loadavg"
            loadavg.write_text("0.00 0.00 0.00 1/100 1\n")
            tracker = scheduler._CpuTracker()

            # Columns: user nice sys idle iowait irq softirq steal guest guest_nice
            stat.write_text(
                "cpu  1000 0 0 1000 0 0 0 0 500 0\n"
                "cpu0  100 0 0  100 0 0 0 0  50 0\n"
                "cpu1  100 0 0  100 0 0 0 0  50 0\n"
                "cpu2  400 0 0  400 0 0 0 0 200 0\n"
                "cpu3  400 0 0  400 0 0 0 0 200 0\n"
            )
            tracker._host({0, 1}, 2.0, stat_path=stat, loadavg_path=loadavg)

            # cpu0, cpu1: +50 user (all 50 guest) and +50 idle -> 50% busy (NOT 66.7%).
            # cpu2, cpu3: +1000 user, +0 idle -> must be ignored for affinity {0, 1}.
            stat.write_text(
                "cpu  2100 0 0 1100 0 0 0 0 600 0\n"
                "cpu0  150 0 0  150 0 0 0 0 100 0\n"
                "cpu1  150 0 0  150 0 0 0 0 100 0\n"
                "cpu2  900 0 0  400 0 0 0 0 200 0\n"
                "cpu3  900 0 0  400 0 0 0 0 200 0\n"
            )
            busy = tracker._host({0, 1}, 2.0, stat_path=stat, loadavg_path=loadavg)
            self.assertAlmostEqual(busy, 0.50)

            # Changing affinity resets delta instead of subtracting mismatched CPU sets.
            tracker._host({2, 3}, 2.0, stat_path=stat, loadavg_path=loadavg)
            stat.write_text(
                "cpu  2100 0 0 1300 0 0 0 0 600 0\n"
                "cpu0  150 0 0  150 0 0 0 0 100 0\n"
                "cpu1  150 0 0  150 0 0 0 0 100 0\n"
                "cpu2  900 0 0  500 0 0 0 0 200 0\n"
                "cpu3  900 0 0  500 0 0 0 0 200 0\n"
            )
            busy_idle = tracker._host({2, 3}, 2.0, stat_path=stat, loadavg_path=loadavg)
            self.assertAlmostEqual(busy_idle, 0.0)

            # Aggregate line fallback also excludes guest/guest_nice.
            t_agg = scheduler._CpuTracker()
            stat.write_text("cpu  100 0 0 100 0 0 0 0 50 0\n")
            t_agg._host(None, 2.0, stat_path=stat, loadavg_path=loadavg)
            stat.write_text("cpu  150 0 0 150 0 0 0 0 100 0\n")
            self.assertAlmostEqual(t_agg._host(None, 2.0, stat_path=stat, loadavg_path=loadavg), 0.50)

    def test_ancestor_quota_catches_sibling_contention_and_host_contention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cgroup"
            parent = root / "user.slice"
            child = parent / "app.scope"
            child.mkdir(parents=True)
            (parent / "cpu.max").write_text("200000 100000")
            (child / "cpu.max").write_text("100000 100000")
            (parent / "cpu.stat").write_text("usage_usec 100000\n")
            (child / "cpu.stat").write_text("usage_usec 100000\n")

            _, _, _, _, quotas = scheduler._read_cgroup_limits([child, parent, root], mem_free=8 * GIB, mem_total=8 * GIB, affinity={0, 1})
            self.assertEqual(quotas, [(parent, 2.0), (child, 1.0)])

            tracker = scheduler._CpuTracker()
            self.assertEqual(tracker._cgroup(quotas), 0.0)
            time.sleep(0.025)
            # Simulate parent burning ~2 cores (siblings busy) while child stays idle.
            (parent / "cpu.stat").write_text("usage_usec 150000\n")
            (child / "cpu.stat").write_text("usage_usec 100000\n")
            busy = tracker._cgroup(quotas)
            self.assertGreater(busy, 0.5)

            # Host contention is not overlooked when cgroup quota is idle.
            orig_host = tracker._host
            orig_cg = tracker._cgroup
            tracker._host = lambda *_a, **_kw: 0.90  # type: ignore[method-assign]
            tracker._cgroup = lambda *_a, **_kw: 0.0  # type: ignore[method-assign]
            try:
                self.assertAlmostEqual(tracker.sample({0, 1}, 2.0, quotas), 0.90)
            finally:
                tracker._host = orig_host  # type: ignore[method-assign]
                tracker._cgroup = orig_cg  # type: ignore[method-assign]

    def test_live_observe_sanity(self) -> None:
        r = observe()
        self.assertGreater(r.cpu_count, 0.0)
        self.assertGreaterEqual(r.memory_total, 0)
        self.assertGreaterEqual(r.memory_free, 0)
        self.assertLessEqual(r.memory_free, r.memory_total)
        self.assertGreaterEqual(r.cpu_busy, 0.0)
        self.assertLessEqual(r.cpu_busy, 1.0)
        self.assertGreaterEqual(r.memory_pressure, 0.0)
        self.assertLessEqual(r.memory_pressure, 1.0)


class ScheduleTests(unittest.TestCase):
    def test_empty_queue(self) -> None:
        base_threads = threading.active_count()
        events: list[dict[str, object]] = []
        sampled = False

        def bad_sample() -> Resources:
            nonlocal sampled
            sampled = True
            raise AssertionError("sample must not be called for empty queue")

        result = schedule([], lambda x: x, Demand(1.0, GIB), reserve=100 * GIB, sample=bad_sample, on_event=events.append)
        self.assertEqual(result, [])
        self.assertFalse(sampled)
        self.assertEqual(events, [{"event": "idle", "running": 0, "waiting": 0}])
        self.assertEqual(threading.active_count(), base_threads)

    def test_impossible_static_requests_fail_immediately(self) -> None:
        for res, demand, reserve, needle in (
            (_res(cpu_count=2.0), Demand(4.0, GIB), 0, "CPU"),
            (_res(memory_total=4 * GIB, memory_free=4 * GIB), Demand(1.0, GIB), 5 * GIB, "reserve"),
            (_res(memory_total=4 * GIB, memory_free=4 * GIB), Demand(1.0, 3 * GIB), 2 * GIB, "total memory"),
        ):
            ran = []
            with self.assertRaises(ValueError) as ctx:
                schedule([1], ran.append, demand, reserve=reserve, sample=lambda r=res: r)
            self.assertIn(needle, str(ctx.exception))
            self.assertEqual(ran, [])

    def test_ordering_parallelism_and_events_without_task_contents(self) -> None:
        base_threads = threading.active_count()
        secret_jobs = ["SECRET_ALPHA", "SECRET_BETA", "SECRET_GAMMA", "SECRET_DELTA"]
        events: list[dict[str, object]] = []
        lock = threading.Lock()
        active = 0
        peak = 0
        both_started = threading.Event()

        def worker(item: str) -> str:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active >= 2:
                    both_started.set()
            if item == "SECRET_ALPHA":
                both_started.wait(timeout=1.0)
                time.sleep(0.05)
            elif item == "SECRET_BETA":
                both_started.wait(timeout=1.0)
                time.sleep(0.01)
            with lock:
                active -= 1
            return f"done:{item}"

        res = _res(cpu_count=2.0, memory_free=8 * GIB, memory_total=8 * GIB)
        out = schedule(
            secret_jobs,
            worker,
            Demand(1.0, GIB),
            reserve=GIB,
            sample=lambda: res,
            on_event=events.append,
        )
        self.assertEqual(out, [f"done:{j}" for j in secret_jobs])
        self.assertEqual(peak, 2)
        self.assertEqual(threading.active_count(), base_threads)

        self.assertEqual(events[-1], {"event": "idle", "running": 0, "waiting": 0})
        for ev in events:
            self.assertNotIn("SECRET_", repr(ev))
            self.assertIn("running", ev)
            self.assertIn("waiting", ev)
            if ev["event"] == "idle":
                self.assertNotIn("index", ev)
            else:
                self.assertIn("index", ev)
        self.assertEqual([e["index"] for e in events if e["event"] == "queued"], [0, 1, 2, 3])
        self.assertEqual(sorted(e["index"] for e in events if e["event"] == "finish"), [0, 1, 2, 3])

    def test_pressure_reduces_without_preemption_and_scales_up_after_release(self) -> None:
        base_threads = threading.active_count()
        state_lock = threading.Lock()
        pressure = 0.20  # Allows floor(4 * 0.25) = 1 job at a time
        active = 0
        peak_under_pressure = 0
        peak_after_release = 0
        released_gate = threading.Event()
        samples = 0

        def sample() -> Resources:
            nonlocal samples
            with state_lock:
                samples += 1
                p = pressure
            return _res(cpu_count=4.0, memory_free=8 * GIB, memory_total=8 * GIB, memory_pressure=p)

        def worker(idx: int) -> int:
            nonlocal active, peak_under_pressure, peak_after_release, pressure
            with state_lock:
                active += 1
                if pressure > 0.05:
                    peak_under_pressure = max(peak_under_pressure, active)
                else:
                    peak_after_release = max(peak_after_release, active)
            if idx == 0:
                # Raise pressure to pause new starts while job 0 keeps running, then release.
                with state_lock:
                    pressure = 0.50
                time.sleep(0.05)
                with state_lock:
                    pressure = 0.0
            else:
                released_gate.wait(timeout=0.05)
                time.sleep(0.04)
            with state_lock:
                active -= 1
            return idx

        out = schedule(
            list(range(5)),
            worker,
            Demand(1.0, GIB),
            reserve=0,
            sample=sample,
        )
        self.assertEqual(out, [0, 1, 2, 3, 4])
        self.assertEqual(peak_under_pressure, 1)
        self.assertGreaterEqual(peak_after_release, 2)
        self.assertGreaterEqual(samples, 2)
        self.assertEqual(threading.active_count(), base_threads)

    def test_memory_release_scales_up_and_no_startup_flood(self) -> None:
        base_threads = threading.active_count()
        lock = threading.Lock()
        active = 0
        peak = 0
        mem_free = 4 * GIB  # reserve=2 GiB, demand=2 GiB -> starts 1 job initially
        first_started = threading.Event()

        def sample() -> Resources:
            with lock:
                free = mem_free
            return _res(cpu_count=8.0, memory_free=free, memory_total=16 * GIB)

        def worker(idx: int) -> int:
            nonlocal active, peak, mem_free
            with lock:
                active += 1
                peak = max(peak, active)
            if idx == 0:
                first_started.set()
                time.sleep(0.04)
                with lock:
                    mem_free = 12 * GIB  # desktop releases 8 GiB -> allows 4 total (1 running + 3 new)
                time.sleep(0.08)
            else:
                time.sleep(0.06)
            with lock:
                active -= 1
            return idx

        out = schedule(list(range(4)), worker, Demand(1.0, 2 * GIB), reserve=2 * GIB, sample=sample)
        self.assertEqual(out, [0, 1, 2, 3])
        self.assertEqual(peak, 4)
        self.assertEqual(threading.active_count(), base_threads)

    def test_constant_unallocated_sample_does_not_flood(self) -> None:
        lock = threading.Lock()
        active = 0
        peak = 0

        def worker(idx: int) -> int:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return idx

        # Desktop uses 4 GiB (12 GiB free of 16 GiB), reserve=2 GiB, demand=2 GiB -> max 5 concurrent.
        res = _res(cpu_count=16.0, memory_free=12 * GIB, memory_total=16 * GIB)
        out = schedule(list(range(8)), worker, Demand(1.0, 2 * GIB), reserve=2 * GIB, sample=lambda: res)
        self.assertEqual(out, list(range(8)))
        self.assertEqual(peak, 5)

    def test_dynamic_already_accounted_memory_does_not_double_count(self) -> None:
        lock = threading.Lock()
        active = 0
        peak = 0
        allocated = 0

        def sample() -> Resources:
            with lock:
                used = allocated
            return _res(cpu_count=8.0, memory_free=12 * GIB - used, memory_total=12 * GIB)

        def worker(idx: int) -> int:
            nonlocal active, peak, allocated
            with lock:
                active += 1
                peak = max(peak, active)
                allocated += 2 * GIB
            time.sleep(0.06)
            with lock:
                allocated -= 2 * GIB
                active -= 1
            return idx

        # 12 GiB free, 2 GiB reserve, 2 GiB/job -> 5 concurrent (must not shrink due to double counting).
        out = schedule(list(range(5)), worker, Demand(1.0, 2 * GIB), reserve=2 * GIB, sample=sample)
        self.assertEqual(out, [0, 1, 2, 3, 4])
        self.assertEqual(peak, 5)

    def test_cancel_stops_dispatch_and_joins_running(self) -> None:
        base_threads = threading.active_count()
        cancel = threading.Event()
        events: list[dict[str, object]] = []
        started: list[int] = []
        finished: list[int] = []
        lock = threading.Lock()

        def worker(idx: int) -> int:
            with lock:
                started.append(idx)
            cancel.set()
            time.sleep(0.04)
            with lock:
                finished.append(idx)
            return idx * 10

        res = _res(cpu_count=2.0, memory_free=8 * GIB, memory_total=8 * GIB)
        out = schedule(list(range(6)), worker, Demand(1.0, GIB), reserve=0, sample=lambda: res, on_event=events.append, cancel=cancel)
        self.assertEqual(sorted(started), sorted(finished))
        self.assertLessEqual(len(started), 2)
        self.assertGreaterEqual(len(started), 1)
        self.assertEqual(out, [i * 10 for i in sorted(started)])
        self.assertEqual(events[-1], {"event": "idle", "running": 0, "waiting": 6 - len(started)})
        self.assertEqual(threading.active_count(), base_threads)

    def test_preset_cancel_dispatches_nothing(self) -> None:
        cancel = threading.Event()
        cancel.set()
        events: list[dict[str, object]] = []
        out = schedule([1, 2, 3], lambda x: x, Demand(1.0, GIB), reserve=0, sample=lambda: _res(), on_event=events.append, cancel=cancel)
        self.assertEqual(out, [])
        self.assertEqual(events[-1], {"event": "idle", "running": 0, "waiting": 3})

    def test_fail_fast_cleans_up_siblings_and_does_not_retry(self) -> None:
        base_threads = threading.active_count()
        events: list[dict[str, object]] = []
        attempts: dict[int, int] = {}
        sibling_finished = threading.Event()
        both_running = threading.Barrier(2, timeout=1.0)
        lock = threading.Lock()

        class Boom(RuntimeError):
            pass

        def worker(idx: int) -> int:
            with lock:
                attempts[idx] = attempts.get(idx, 0) + 1
            if idx < 2:
                both_running.wait()
            if idx == 0:
                raise Boom("SECRET_ERR_DETAIL")
            time.sleep(0.05)
            sibling_finished.set()
            return idx

        res = _res(cpu_count=2.0, memory_free=8 * GIB, memory_total=8 * GIB)
        with self.assertRaises(Boom):
            schedule(list(range(5)), worker, Demand(1.0, GIB), reserve=0, sample=lambda: res, on_event=events.append)

        self.assertTrue(sibling_finished.is_set())
        self.assertEqual(attempts, {0: 1, 1: 1})
        self.assertEqual(threading.active_count(), base_threads)
        for ev in events:
            self.assertNotIn("SECRET_ERR_DETAIL", repr(ev))
        self.assertTrue(any(e["event"] == "failed" and e["index"] == 0 for e in events))
        self.assertEqual(events[-1], {"event": "idle", "running": 0, "waiting": 3})

    def test_queues_while_temporarily_short_on_free_memory(self) -> None:
        lock = threading.Lock()
        mem_free = GIB

        def release_soon() -> None:
            nonlocal mem_free
            time.sleep(0.04)
            with lock:
                mem_free = 6 * GIB

        def sample() -> Resources:
            with lock:
                free = mem_free
            return _res(cpu_count=2.0, memory_free=free, memory_total=8 * GIB)

        t = threading.Thread(target=release_soon)
        t.start()
        try:
            out = schedule(
                [10, 20],
                lambda x: x + 1,
                Demand(1.0, 2 * GIB),
                reserve=2 * GIB,
                sample=sample,
            )
        finally:
            t.join()
        self.assertEqual(out, [11, 21])

    def test_thread_start_failure_not_masked_and_cleans_up_started_jobs(self) -> None:
        base_threads = threading.active_count()
        events: list[dict[str, object]] = []
        job0_finished = threading.Event()
        real_thread = threading.Thread
        created = 0

        class StartFailError(RuntimeError):
            pass

        class FlakyThread(real_thread):
            def start(self) -> None:
                nonlocal created
                created += 1
                if created == 2:
                    raise StartFailError("can't start new thread")
                super().start()

        def worker(idx: int) -> int:
            time.sleep(0.05)
            if idx == 0:
                job0_finished.set()
            return idx

        orig_thread = scheduler.threading.Thread
        scheduler.threading.Thread = FlakyThread  # type: ignore[misc]
        try:
            # 1-core batch of 2 jobs: job 0 starts, job 1 fails to start.
            res = _res(cpu_count=2.0, memory_free=8 * GIB, memory_total=8 * GIB)
            with self.assertRaises(StartFailError):
                schedule([0, 1, 2], worker, Demand(1.0, GIB), reserve=0, sample=lambda: res, on_event=events.append)
        finally:
            scheduler.threading.Thread = orig_thread  # type: ignore[misc]

        self.assertTrue(job0_finished.is_set())
        self.assertEqual(threading.active_count(), base_threads)
        self.assertEqual(events[-1], {"event": "idle", "running": 0, "waiting": 2})

    def test_thread_start_failure_on_first_job_propagates_cleanly(self) -> None:
        base_threads = threading.active_count()
        events: list[dict[str, object]] = []
        real_thread = threading.Thread

        class StartFailError(RuntimeError):
            pass

        class FailingThread(real_thread):
            def start(self) -> None:
                raise StartFailError("os thread limit")

        orig_thread = scheduler.threading.Thread
        scheduler.threading.Thread = FailingThread  # type: ignore[misc]
        try:
            with self.assertRaises(StartFailError):
                schedule([0, 1], lambda x: x, Demand(1.0, GIB), reserve=0, sample=lambda: _res(), on_event=events.append)
        finally:
            scheduler.threading.Thread = orig_thread  # type: ignore[misc]

        self.assertEqual(threading.active_count(), base_threads)
        self.assertEqual(events[-1], {"event": "idle", "running": 0, "waiting": 2})


class InspectableSchedulingTests(unittest.TestCase):
    def test_explain_wait_structured_reasons_cpu_memory_psi_infeasible(self) -> None:
        d = Demand(1.0, GIB)
        self.assertIsNone(scheduler.explain_wait(_res(), d, running=0, waiting=0, reserve=0))
        self.assertIsNone(scheduler.explain_wait(_res(cpu_count=4.0), d, running=0, waiting=2, reserve=GIB))

        infeasible_cpu = scheduler.explain_wait(_res(cpu_count=0.5), d, running=0, waiting=1, reserve=0)
        self.assertIsNotNone(infeasible_cpu)
        assert infeasible_cpu is not None
        self.assertEqual(infeasible_cpu.code, "infeasible_cpu")
        self.assertEqual(infeasible_cpu.category, "infeasible")

        infeasible_reserve = scheduler.explain_wait(_res(memory_total=2 * GIB, memory_free=2 * GIB), d, running=0, waiting=1, reserve=3 * GIB)
        self.assertIsNotNone(infeasible_reserve)
        assert infeasible_reserve is not None
        self.assertEqual(infeasible_reserve.code, "infeasible_reserve")
        self.assertEqual(infeasible_reserve.category, "infeasible")

        infeasible_mem = scheduler.explain_wait(_res(memory_total=2 * GIB, memory_free=2 * GIB), Demand(1.0, 2 * GIB), running=0, waiting=1, reserve=GIB)
        self.assertIsNotNone(infeasible_mem)
        assert infeasible_mem is not None
        self.assertEqual(infeasible_mem.code, "infeasible_memory")
        self.assertEqual(infeasible_mem.category, "infeasible")

        cpu_pause = scheduler.explain_wait(_res(cpu_busy=0.96, memory_pressure=0.30), d, running=0, waiting=2, reserve=0)
        self.assertIsNotNone(cpu_pause)
        assert cpu_pause is not None
        self.assertEqual(cpu_pause.code, "cpu_busy_pause")
        self.assertEqual(cpu_pause.category, "cpu")
        self.assertIn("cpu_busy_pause", cpu_pause.factors)
        self.assertIn("memory_pressure_pause", cpu_pause.factors)

        psi_pause = scheduler.explain_wait(_res(memory_pressure=0.25), d, running=0, waiting=2, reserve=0)
        self.assertIsNotNone(psi_pause)
        assert psi_pause is not None
        self.assertEqual(psi_pause.code, "memory_pressure_pause")
        self.assertEqual(psi_pause.category, "memory")

        cpu_slots = scheduler.explain_wait(_res(cpu_count=1.5), d, running=1, waiting=2, reserve=0)
        self.assertIsNotNone(cpu_slots)
        assert cpu_slots is not None
        self.assertEqual(cpu_slots.code, "cpu_slots_exhausted")
        self.assertEqual(cpu_slots.category, "cpu")

        mem_reserve = scheduler.explain_wait(_res(memory_free=GIB + 1, memory_total=8 * GIB), Demand(1.0, 2 * GIB), running=0, waiting=1, reserve=GIB)
        self.assertIsNotNone(mem_reserve)
        assert mem_reserve is not None
        self.assertEqual(mem_reserve.code, "memory_reserve")
        self.assertEqual(mem_reserve.category, "memory")

        mem_startup = scheduler.explain_wait(
            _res(memory_free=GIB, memory_total=8 * GIB),
            Demand(1.0, 2 * GIB),
            running=1,
            waiting=1,
            reserve=GIB,
            startup_reserved_memory=2 * GIB,
        )
        self.assertIsNotNone(mem_startup)
        assert mem_startup is not None
        self.assertEqual(mem_startup.code, "memory_startup_reservation")
        self.assertEqual(mem_startup.category, "memory")

        mem_slots = scheduler.explain_wait(_res(cpu_count=8.0, memory_free=8 * GIB, memory_total=4 * GIB), Demand(1.0, 2 * GIB), running=1, waiting=1, reserve=2 * GIB)
        self.assertIsNotNone(mem_slots)
        assert mem_slots is not None
        self.assertEqual(mem_slots.code, "memory_slots_exhausted")
        self.assertEqual(mem_slots.category, "memory")

        cpu_busy = scheduler.explain_wait(_res(cpu_count=4.0, cpu_busy=0.80), d, running=1, waiting=3, reserve=0)
        self.assertIsNotNone(cpu_busy)
        assert cpu_busy is not None
        self.assertEqual(cpu_busy.code, "cpu_busy_limit")
        self.assertEqual(cpu_busy.category, "cpu")

        psi_throttle_zero = scheduler.explain_wait(_res(cpu_count=4.0, memory_pressure=0.24), d, running=1, waiting=2, reserve=0)
        self.assertIsNotNone(psi_throttle_zero)
        assert psi_throttle_zero is not None
        self.assertEqual(psi_throttle_zero.code, "memory_pressure_throttle")
        self.assertEqual(psi_throttle_zero.category, "memory")

        psi_throttle_partial = scheduler.explain_wait(_res(cpu_count=8.0, memory_pressure=0.15), d, running=0, waiting=8, reserve=0)
        self.assertIsNotNone(psi_throttle_partial)
        assert psi_throttle_partial is not None
        self.assertEqual(psi_throttle_partial.code, "memory_pressure_throttle")
        self.assertEqual(psi_throttle_partial.category, "memory")

    def test_observe_details_reports_cgroup_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cgroup"
            parent = root / "user.slice"
            child = parent / "app.scope"
            child.mkdir(parents=True)
            (parent / "memory.max").write_text(str(8 * GIB))
            (parent / "memory.current").write_text(str(2 * GIB))
            (parent / "memory.stat").write_text(f"inactive_file {GIB}\n")
            (parent / "cpu.max").write_text("150000 100000")
            (parent / "cpu.stat").write_text("usage_usec 1000\n")
            (parent / "cpuset.cpus.effective").write_text("0-3")
            (parent / "memory.pressure").write_text("some avg10=2.00 avg60=0.00 total=1\n")

            proc_cg = Path(tmp) / "self_cgroup"
            proc_cg.write_text("0::/user.slice/app.scope\n")
            meminfo = Path(tmp) / "meminfo"
            meminfo.write_text("MemTotal: 16777216 kB\nMemAvailable: 12582912 kB\n")
            host_psi = Path(tmp) / "psi_mem"
            host_psi.write_text("some avg10=0.50 avg60=0.00 total=1\n")

            dirs = scheduler._cgroup_dirs(proc_cg, root)
            obs = scheduler.observe_details()
            self.assertIsInstance(obs, scheduler.Observation)
            self.assertIsInstance(obs.coverage, scheduler.CgroupCoverage)
            self.assertGreater(obs.resources.cpu_count, 0.0)

            mem_free, mem_total, meminfo_ok = scheduler._read_meminfo_detailed(meminfo)
            self.assertTrue(meminfo_ok)
            self.assertEqual(mem_total, 16 * GIB)
            cpus, mfree, mtotal, _allowed, quotas, cg_cov = scheduler._read_cgroup_limits_detailed(dirs, mem_free, mem_total, {0, 1})
            self.assertAlmostEqual(cpus, 1.5)
            self.assertEqual(mtotal, 8 * GIB)
            self.assertEqual(mfree, 7 * GIB)
            self.assertEqual(quotas, [(parent, 1.5)])
            self.assertTrue(cg_cov["cpuset_active"])
            self.assertTrue(cg_cov["cpu_quota_active"])
            self.assertTrue(cg_cov["memory_max_active"])
            self.assertTrue(cg_cov["memory_current_active"])
            self.assertTrue(cg_cov["memory_stat_active"])

            psi, cg_psi_ok, host_psi_ok = scheduler._read_memory_pressure_detailed(dirs, host_psi)
            self.assertAlmostEqual(psi, 0.02)
            self.assertTrue(cg_psi_ok)
            self.assertTrue(host_psi_ok)

            # Without cgroup v2 or host PSI, coverage explicitly reports False.
            _, _, _, _, empty_quotas, empty_cov = scheduler._read_cgroup_limits_detailed([], mem_free, mem_total, {0, 1})
            self.assertEqual(empty_quotas, [])
            self.assertFalse(any(empty_cov.values()))
            psi0, cg_psi0, host_psi0 = scheduler._read_memory_pressure_detailed([], Path(tmp) / "missing_psi")
            self.assertEqual(psi0, 0.0)
            self.assertFalse(cg_psi0)
            self.assertFalse(host_psi0)

    def test_schedule_emits_structured_wait_events_and_timing(self) -> None:
        base_threads = threading.active_count()
        events: list[dict[str, object]] = []
        pressure = 0.40
        samples = 0
        lock = threading.Lock()

        def sample() -> Resources:
            nonlocal samples, pressure
            with lock:
                samples += 1
                if samples >= 4:
                    pressure = 0.0
                p = pressure
            return _res(cpu_count=2.0, memory_free=8 * GIB, memory_total=8 * GIB, memory_pressure=p)

        def worker(idx: int) -> int:
            time.sleep(0.02)
            return idx

        out = schedule([10, 20], worker, Demand(1.0, GIB), reserve=0, sample=sample, on_event=events.append)
        self.assertEqual(out, [10, 20])
        self.assertEqual(threading.active_count(), base_threads)
        wait_events = [e for e in events if e["event"] == "wait"]
        self.assertGreaterEqual(len(wait_events), 1)
        self.assertEqual(wait_events[0]["reason"], "memory_pressure_pause")
        self.assertEqual(wait_events[0]["category"], "memory")
        self.assertEqual(wait_events[0]["index"], 0)
        # Transition-based emission avoids spamming identical wait events every poll tick.
        pause_events_for_idx0 = [
            e for e in wait_events if e["reason"] == "memory_pressure_pause" and e["index"] == 0 and e["running"] == 0 and e["waiting"] == 2
        ]
        self.assertEqual(len(pause_events_for_idx0), 1)

        start_events = [e for e in events if e["event"] == "start"]
        finish_events = [e for e in events if e["event"] == "finish"]
        self.assertEqual(len(start_events), 2)
        self.assertEqual(len(finish_events), 2)
        for ev in start_events:
            self.assertIsInstance(ev.get("queueWaitSeconds"), float)
            self.assertGreaterEqual(ev["queueWaitSeconds"], 0.0)  # type: ignore[arg-type]
        for ev in finish_events:
            self.assertIsInstance(ev.get("runSeconds"), float)
            self.assertGreaterEqual(ev["runSeconds"], 0.01)  # type: ignore[arg-type]
            self.assertIsInstance(ev.get("queueWaitSeconds"), float)
        self.assertEqual(events[-1], {"event": "idle", "running": 0, "waiting": 0})

    def test_schedule_cpu_busy_pause_and_memory_reserve_wait_events(self) -> None:
        # CPU busy pause -> recover
        cpu_events: list[dict[str, object]] = []
        cpu_samples = 0

        def cpu_sample() -> Resources:
            nonlocal cpu_samples
            cpu_samples += 1
            busy = 0.97 if cpu_samples <= 2 else 0.0
            return _res(cpu_count=2.0, cpu_busy=busy)

        self.assertEqual(schedule([1], lambda x: x, Demand(1.0, GIB), reserve=0, sample=cpu_sample, on_event=cpu_events.append), [1])
        self.assertTrue(any(e["event"] == "wait" and e["reason"] == "cpu_busy_pause" and e["category"] == "cpu" for e in cpu_events))
        self.assertEqual(cpu_events[-1], {"event": "idle", "running": 0, "waiting": 0})

        # Memory reserve short -> recover
        mem_events: list[dict[str, object]] = []
        mem_samples = 0

        def mem_sample() -> Resources:
            nonlocal mem_samples
            mem_samples += 1
            free = GIB if mem_samples <= 2 else 6 * GIB
            return _res(cpu_count=2.0, memory_free=free, memory_total=8 * GIB)

        self.assertEqual(schedule([2], lambda x: x, Demand(1.0, 2 * GIB), reserve=2 * GIB, sample=mem_sample, on_event=mem_events.append), [2])
        self.assertTrue(any(e["event"] == "wait" and e["reason"] == "memory_reserve" and e["category"] == "memory" for e in mem_events))
        self.assertEqual(mem_events[-1], {"event": "idle", "running": 0, "waiting": 0})

    def test_schedule_partial_core_wait_and_cancel_returns_zero_idle(self) -> None:
        base_threads = threading.active_count()
        events: list[dict[str, object]] = []
        cancel = threading.Event()
        active = peak = 0
        lock = threading.Lock()
        first_started = threading.Event()

        def worker(idx: int) -> int:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            first_started.set()
            time.sleep(0.05)
            cancel.set()
            with lock:
                active -= 1
            return idx

        # Partial cores (1.5) allow 1 worker of demand 1.0; jobs 1 & 2 wait for CPU slot before cancel fires.
        res = _res(cpu_count=1.5, memory_free=8 * GIB, memory_total=8 * GIB)
        out = schedule([0, 1, 2], worker, Demand(1.0, GIB), reserve=0, sample=lambda: res, on_event=events.append, cancel=cancel)
        self.assertEqual(out, [0])
        self.assertEqual(peak, 1)
        self.assertEqual(threading.active_count(), base_threads)
        self.assertTrue(any(e["event"] == "wait" and e["reason"] == "cpu_slots_exhausted" and e["index"] == 1 for e in events))
        self.assertEqual(events[-1], {"event": "idle", "running": 0, "waiting": 2})


if __name__ == "__main__":
    unittest.main()
