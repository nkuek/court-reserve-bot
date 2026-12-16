"""One table of booking and open play runs, whichever front end started them, for the HTTP API's GET /tasks."""

import asyncio
import logging
import threading

from constants import now_eastern

log = logging.getLogger(__name__)

FINISHED_KEEP = 20
CANCEL_GRACE_S = 5.0

# Held only for in-memory changes. The HTTP thread reads the table while the bot's loop writes it.
_lock = threading.Lock()
_tasks: dict[str, dict] = {}
_procs: dict[str, object] = {}
_ended: list[str] = []


def register(task_id: str, kind: str, summary: str, process=None, schedule_id: int | None = None) -> dict:
    """Add a running task. kind is book or openplay."""
    task = {"id": task_id, "kind": kind, "status": "running", "started_at": now_eastern().isoformat(), "summary": summary}
    if schedule_id is not None:
        task["schedule_id"] = schedule_id
    with _lock:
        _tasks[task_id] = task
        if process is not None:
            _procs[task_id] = process
    log.info(f"Task {task_id} started: {summary}")
    return dict(task)


def get(task_id: str) -> dict | None:
    with _lock:
        task = _tasks.get(task_id)
        return dict(task) if task else None


def is_running(task_id: str) -> bool:
    """True while the task's process has not ended, even after a cancel request."""
    with _lock:
        return task_id in _tasks and task_id not in _ended


def finish(task_id: str, returncode: int | None, cancelled: bool = False) -> str | None:
    """Record the end of a task and return its final status, or None when it is unknown or already ended.

    A negative return code means SIGTERM or SIGKILL ended the process, which every cancel path sends.
    A None return code means the bot's runner failed before the process ended normally.
    """
    with _lock:
        task = _tasks.get(task_id)
        if task is None or task_id in _ended:
            return None
        if task["status"] != "cancelled":
            if cancelled or (returncode is not None and returncode < 0):
                task["status"] = "cancelled"
            elif returncode == 0:
                task["status"] = "done"
            else:
                task["status"] = "failed"
        _procs.pop(task_id, None)
        _ended.append(task_id)
        while len(_ended) > FINISHED_KEEP:
            _tasks.pop(_ended.pop(0), None)
        status = task["status"]
    log.info(f"Task {task_id} ended: {status} (exit {returncode})")
    return status


def list_tasks() -> list[dict]:
    """Every running task and the last finished ones, newest first."""
    with _lock:
        out = [dict(t) for t in _tasks.values()]
    out.sort(key=lambda t: t["started_at"], reverse=True)
    return out


async def cancel(task_id: str) -> dict | None:
    """Mark the task cancelled and stop its process. Returns the task, or None when it has already ended.

    Runs on the bot's loop, because the process belongs to it.
    """
    with _lock:
        task = _tasks.get(task_id)
        process = _procs.get(task_id)
        # An exited process whose runner has not recorded the end yet keeps its real outcome and alert.
        if task is None or task_id in _ended or (process is not None and process.returncode is not None):
            return None
        task["status"] = "cancelled"
    log.info(f"Task {task_id} cancel requested")
    if process is not None:
        try:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=CANCEL_GRACE_S)
            except asyncio.TimeoutError:
                log.warning(f"Task {task_id} ignored SIGTERM for {CANCEL_GRACE_S:.0f}s, killing it")
                process.kill()
                await process.wait()
        except ProcessLookupError:
            pass
    return get(task_id)


def _reset_for_tests() -> None:
    with _lock:
        _tasks.clear()
        _procs.clear()
        _ended.clear()
