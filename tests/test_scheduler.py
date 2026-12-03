import time

import pytest

from router_monitor.scheduler import TaskScheduler


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def test_register_validation():
    with TaskScheduler() as sched:
        with pytest.raises(ValueError):
            sched.register("", 10, lambda: 1)
        with pytest.raises(ValueError):
            sched.register("a", 0, lambda: 1)
        with pytest.raises(ValueError):
            sched.register("a", 10, lambda: 1, timeout_seconds=0)


def test_due_tasks_and_intervals():
    clk = FakeClock(100.0)
    calls = []
    with TaskScheduler(clock=clk) as sched:
        sched.register("fast", 10, lambda: calls.append("fast") or "f", run_immediately=True)
        sched.register("slow", 30, lambda: calls.append("slow") or "s", run_immediately=False)

        assert sched.due_tasks() == ["fast"]
        res = sched.run_due()
        assert list(res.keys()) == ["fast"]
        assert res["fast"].ok is True and res["fast"].value == "f"
        assert sched.due_tasks() == []

        clk.advance(10.0)
        assert sched.due_tasks() == ["fast"]
        sched.run_due()
        assert sched.due_tasks() == []

        clk.advance(20.0)  # now = 130.0 -> both fast (110+10=120 <= 130) and slow (100+30=130) due
        assert sched.due_tasks() == ["fast", "slow"]
        res2 = sched.run_due()
        assert set(res2.keys()) == {"fast", "slow"}
        assert calls.count("fast") == 3
        assert calls.count("slow") == 1


def test_no_burst_catchup_after_long_delay():
    clk = FakeClock(100.0)
    count = 0

    def inc():
        nonlocal count
        count += 1
        return count

    with TaskScheduler(clock=clk) as sched:
        sched.register("t", 10, inc, run_immediately=True)
        sched.run_due()
        assert count == 1

        # Jump 1000s ahead: should run ONCE and schedule next_run = 1100 + 10 = 1110
        clk.advance(1000.0)
        res = sched.run_due()
        assert res["t"].value == 2
        assert sched.due_tasks() == []
        task = sched.get_task("t")
        assert task is not None and task.next_run == 1110.0


def test_exception_isolation():
    clk = FakeClock(10.0)

    def boom():
        raise RuntimeError("kaboom")

    with TaskScheduler(clock=clk, max_workers=2) as sched:
        sched.register("bad", 5, boom)
        sched.register("good", 5, lambda: 42)
        res = sched.run_due()
        assert res["bad"].ok is False
        assert "RuntimeError: kaboom" in (res["bad"].error or "")
        assert res["good"].ok is True
        assert res["good"].value == 42


def test_timeout_isolation_and_concurrency():
    clk = FakeClock(0.0)

    def slow():
        time.sleep(0.25)
        return "late"

    def fast():
        time.sleep(0.01)
        return "quick"

    with TaskScheduler(clock=clk, max_workers=2) as sched:
        sched.register("slow", 10, slow, timeout_seconds=0.05)
        sched.register("fast", 10, fast, timeout_seconds=1.0)
        res = sched.run_due()
        assert res["slow"].ok is False
        assert "timeout" in (res["slow"].error or "")
        assert res["fast"].ok is True
        assert res["fast"].value == "quick"


def test_closed_scheduler_raises():
    sched = TaskScheduler()
    sched.register("x", 10, lambda: 1)
    sched.close()
    with pytest.raises(RuntimeError):
        sched.run_due()


def test_running_guard_prevents_resubmission_while_hung():
    import threading

    clk = FakeClock(0.0)
    gate = threading.Event()
    starts = 0

    def hung():
        nonlocal starts
        starts += 1
        gate.wait(timeout=2.0)
        return "done"

    with TaskScheduler(clock=clk, max_workers=2) as sched:
        sched.register("hung", 10, hung, timeout_seconds=0.03)
        r1 = sched.run_due()
        assert r1["hung"].ok is False and "timeout" in (r1["hung"].error or "")
        assert starts == 1

        # Next interval while still running: must not submit a second worker
        clk.advance(10.0)
        r2 = sched.run_due()
        assert r2["hung"].ok is False and r2["hung"].error == "still running"
        assert starts == 1

        # Once finished, next interval runs normally
        gate.set()
        time.sleep(0.05)
        clk.advance(10.0)
        r3 = sched.run_due()
        assert r3["hung"].ok is True and r3["hung"].value == "done"
        assert starts == 2
