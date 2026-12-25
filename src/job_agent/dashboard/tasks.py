"""In-memory background task runner using threading."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable


class TaskStatus(Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class TaskInfo:
    task_id: str
    name: str
    status: TaskStatus
    started_at: datetime
    finished_at: datetime | None = None
    result: Any = None
    error: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    progress: dict = field(default_factory=dict)
    group: str | None = None
    # True from start until the worker function returns: a cancelled task
    # still holds its name/group until its thread has really stopped.
    worker_alive: bool = True


_current = threading.local()


class TaskRunner:
    """Simple in-memory task tracker that runs functions in background threads."""

    def __init__(self) -> None:
        self._tasks: dict[str, TaskInfo] = {}
        self._lock = threading.Lock()

    def run(self, name: str, fn: Callable, *args: Any, **kwargs: Any) -> str:
        """Start a function in a background thread. Returns a task_id."""
        return self._start(name, fn, args, kwargs, exclusive=False)[0]

    def run_exclusive(
        self,
        name: str,
        fn: Callable,
        *args: Any,
        exclusive_group: str | None = None,
        **kwargs: Any,
    ) -> tuple[str, bool]:
        """Start ``fn`` unless a task with this name (or group) is already running.

        ``exclusive_group`` makes tasks with different names (e.g. one per
        profile) exclude each other.

        The check and the registration happen under one lock, so concurrent
        requests cannot both start. Returns (task_id, started); when not
        started, task_id is the already-running task.
        """
        return self._start(
            name, fn, args, kwargs, exclusive=True, group=exclusive_group
        )

    def _start(
        self,
        name: str,
        fn: Callable,
        args: tuple,
        kwargs: dict,
        exclusive: bool,
        group: str | None = None,
    ) -> tuple[str, bool]:
        task_id = uuid.uuid4().hex[:12]
        info = TaskInfo(
            task_id=task_id,
            name=name,
            status=TaskStatus.RUNNING,
            started_at=datetime.now(timezone.utc),
            group=group,
        )
        with self._lock:
            if exclusive:
                for t in self._tasks.values():
                    if t.worker_alive and (
                        t.name == name or (group is not None and t.group == group)
                    ):
                        return t.task_id, False
            self._tasks[task_id] = info

        thread = threading.Thread(
            target=self._execute, args=(task_id, fn, args, kwargs), daemon=True
        )
        try:
            thread.start()
        except Exception:
            # The worker never ran: release the reservation and mark it failed.
            with self._lock:
                info.worker_alive = False
                info.status = TaskStatus.FAILED
                info.error = "Could not start the worker thread"
                info.finished_at = datetime.now(timezone.utc)
            raise
        return task_id, True

    def is_running(self, name: str) -> bool:
        """True if a task with this name is still running."""
        with self._lock:
            return any(
                t.name == name and t.status == TaskStatus.RUNNING
                for t in self._tasks.values()
            )

    def report(self, data: dict) -> None:
        """Update progress for the task running on the calling thread (no-op elsewhere)."""
        task_id = getattr(_current, "task_id", None)
        if task_id:
            self.update_progress(task_id, data)

    def _execute(self, task_id: str, fn: Callable, args: tuple, kwargs: dict) -> None:
        _current.task_id = task_id
        try:
            result = fn(*args, **kwargs)
            with self._lock:
                task = self._tasks[task_id]
                if task.status == TaskStatus.CANCELLED:
                    return
                task.status = TaskStatus.COMPLETED
                task.result = result
                task.finished_at = datetime.now(timezone.utc)
        except Exception as exc:
            with self._lock:
                task = self._tasks[task_id]
                if task.status == TaskStatus.CANCELLED:
                    return
                task.status = TaskStatus.FAILED
                task.error = str(exc)
                task.finished_at = datetime.now(timezone.utc)
        finally:
            _current.task_id = None
            with self._lock:
                task = self._tasks.get(task_id)
                if task is not None:
                    task.worker_alive = False

    def cancel(self, task_id: str) -> bool:
        """Signal cancellation for a running task."""
        with self._lock:
            info = self._tasks.get(task_id)
            if info and info.status == TaskStatus.RUNNING:
                info.cancel_event.set()
                info.status = TaskStatus.CANCELLED
                info.finished_at = datetime.now(timezone.utc)
                info.error = "Cancelled by user"
                return True
        return False

    def update_progress(self, task_id: str, data: dict) -> None:
        """Update progress data for a running task."""
        with self._lock:
            info = self._tasks.get(task_id)
            if info and info.status == TaskStatus.RUNNING:
                info.progress.update(data)

    def get_status(self, task_id: str) -> dict[str, Any] | None:
        """Return status dict for a task, or None if not found."""
        with self._lock:
            info = self._tasks.get(task_id)
        if info is None:
            return None
        return {
            "task_id": info.task_id,
            "name": info.name,
            "status": info.status.value,
            "started_at": info.started_at.isoformat(),
            "finished_at": info.finished_at.isoformat() if info.finished_at else None,
            "result": info.result,
            "error": info.error,
            "progress": dict(info.progress),
        }

    def list_tasks(self) -> list[dict[str, Any]]:
        """Return all tasks, most recent first."""
        with self._lock:
            tasks = list(self._tasks.values())
        tasks.sort(key=lambda t: t.started_at, reverse=True)
        return [
            {
                "task_id": t.task_id,
                "name": t.name,
                "status": t.status.value,
                "started_at": t.started_at.isoformat(),
            }
            for t in tasks
        ]


# Module-level singleton
task_runner = TaskRunner()
