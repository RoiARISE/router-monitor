"""軽量マルチ間隔タスクスケジューラ（標準ライブラリのみ）。"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple


@dataclass
class ScheduledTask:
    """定期実行タスクの定義と実行スケジュール状態。"""

    name: str
    interval_seconds: float
    fn: Callable[[], Any]
    timeout_seconds: Optional[float] = None
    last_run: Optional[float] = None
    next_run: Optional[float] = None


@dataclass(frozen=True)
class TaskResult:
    """タスク 1 回分の実行結果。"""

    name: str
    ok: bool
    value: Any = None
    error: Optional[str] = None
    duration_ms: float = 0.0


class TaskScheduler:
    """monotonic クロック駆動の並列タスクスケジューラ。"""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        max_workers: int = 4,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        self._clock = clock
        self._max_workers = max_workers
        self._lock = threading.RLock()
        self._tasks: Dict[str, ScheduledTask] = {}
        self._inflight: Dict[str, concurrent.futures.Future[Tuple[Any, float]]] = {}
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="rm-sched",
        )
        self._closed = False

    def register(
        self,
        name: str,
        interval_seconds: float,
        fn: Callable[[], Any],
        *,
        run_immediately: bool = True,
        timeout_seconds: Optional[float] = None,
    ) -> ScheduledTask:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("task name must be a non-empty string")
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be > 0")
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0 when set")

        now = self._clock()
        next_run = now if run_immediately else now + float(interval_seconds)
        task = ScheduledTask(
            name=name,
            interval_seconds=float(interval_seconds),
            fn=fn,
            timeout_seconds=float(timeout_seconds) if timeout_seconds is not None else None,
            last_run=None,
            next_run=next_run,
        )
        with self._lock:
            self._tasks[name] = task
        return task

    def get_task(self, name: str) -> Optional[ScheduledTask]:
        with self._lock:
            return self._tasks.get(name)

    def due_tasks(self, now: Optional[float] = None) -> List[str]:
        t = self._clock() if now is None else float(now)
        with self._lock:
            return [
                name
                for name, task in self._tasks.items()
                if task.next_run is None or t >= task.next_run
            ]

    def _run_one(self, fn: Callable[[], Any]) -> Tuple[Any, float]:
        start = time.monotonic()
        value = fn()
        return value, (time.monotonic() - start) * 1000.0

    def run_due(self, now: Optional[float] = None) -> Dict[str, TaskResult]:
        t = self._clock() if now is None else float(now)
        results: Dict[str, TaskResult] = {}
        to_run: List[ScheduledTask] = []
        with self._lock:
            if self._closed:
                raise RuntimeError("TaskScheduler is closed")
            due = [
                task
                for task in self._tasks.values()
                if task.next_run is None or t >= task.next_run
            ]
            if not due:
                return {}
            # 遅延時でもバースト追いつき (catch-up) しないよう現在時刻基準で次回時刻を更新
            for task in due:
                task.last_run = t
                task.next_run = t + task.interval_seconds
                existing = self._inflight.get(task.name)
                if existing is not None and not existing.done():
                    results[task.name] = TaskResult(
                        name=task.name,
                        ok=False,
                        value=None,
                        error="still running",
                        duration_ms=0.0,
                    )
                else:
                    to_run.append(task)

        submit_wall = time.monotonic()
        futures: List[Tuple[ScheduledTask, concurrent.futures.Future[Tuple[Any, float]]]] = []
        with self._lock:
            for task in to_run:
                fut = self._executor.submit(self._run_one, task.fn)
                self._inflight[task.name] = fut
                futures.append((task, fut))

        for task, fut in futures:
            try:
                if task.timeout_seconds is not None:
                    remaining = max(0.0, (submit_wall + task.timeout_seconds) - time.monotonic())
                    value, duration_ms = fut.result(timeout=remaining)
                else:
                    value, duration_ms = fut.result()
                results[task.name] = TaskResult(
                    name=task.name,
                    ok=True,
                    value=value,
                    error=None,
                    duration_ms=duration_ms,
                )
            except concurrent.futures.TimeoutError:
                fut.cancel()
                elapsed_ms = (time.monotonic() - submit_wall) * 1000.0
                results[task.name] = TaskResult(
                    name=task.name,
                    ok=False,
                    value=None,
                    error=f"timeout after {task.timeout_seconds}s",
                    duration_ms=elapsed_ms,
                )
            except Exception as exc:
                elapsed_ms = (time.monotonic() - submit_wall) * 1000.0
                results[task.name] = TaskResult(
                    name=task.name,
                    ok=False,
                    value=None,
                    error=f"{type(exc).__name__}: {exc}",
                    duration_ms=elapsed_ms,
                )
        return results

    def close(self, wait: bool = True, timeout: Optional[float] = None) -> None:
        inflight: List[concurrent.futures.Future[Tuple[Any, float]]] = []
        with self._lock:
            if self._closed:
                return
            self._closed = True
            inflight = [f for f in self._inflight.values() if not f.done()]
            for f in inflight:
                f.cancel()
        if timeout is not None and inflight:
            concurrent.futures.wait(inflight, timeout=max(0.0, float(timeout)))
            self._executor.shutdown(wait=False, cancel_futures=True)
        else:
            self._executor.shutdown(wait=wait, cancel_futures=not wait)

    def __enter__(self) -> "TaskScheduler":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close(wait=True)
