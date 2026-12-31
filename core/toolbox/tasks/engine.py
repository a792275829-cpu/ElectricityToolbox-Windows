from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from shared.common.task_output import TaskOutput
from ..page_contracts import is_external_submission

from .events import EventBuffer
from .errors import error_detail
from .history import HISTORY_LIMIT, TaskHistory, safe_replay
from .models import ACTIVE_STATES, CancellationToken, TaskCancelled, TaskEvent, TaskEventKind, TaskSnapshot, TaskState
from .process import ProcessRunner
from .scheduler import AGE_SECONDS, Queue, Resources, Ticket, priority

Worker = Callable[[CancellationToken, Callable[[TaskEvent], None]], Any]
DoneCallback = Callable[[TaskSnapshot], None]
_logger = logging.getLogger(__name__)


def result_paths(result):
    if isinstance(result, TaskOutput):
        values = result.outputs
    elif isinstance(result, Mapping):
        values = result.get("outputs", ())
    elif isinstance(result, Path):
        values = (result,)
    elif isinstance(result, (list, tuple)):
        values = [item for item in result if isinstance(item, Path)]
    else:
        values = ()
    return tuple(dict.fromkeys(str(value) for value in values if isinstance(value, (str, Path))))


def result_warnings(result):
    if isinstance(result, TaskOutput):
        return result.warnings
    if isinstance(result, Mapping):
        return tuple(value for value in (result.get("warnings") or ()) if isinstance(value, str))
    return ()


def needs_verification(external_submission, error):
    if not external_submission:
        return False
    detail = getattr(error, "error_detail", {})
    return not (detail.get("stage") in {"login", "validation"} or getattr(error, "login_kind", None)
                or detail.get("code") in {"input", "dependency"} or isinstance(error, (ValueError, FileNotFoundError)))


class _SnapshotStore(dict):
    """记录每次写入的 revision，供 snapshots() 判断缓存 tuple 是否失效。"""

    __slots__ = ("revision",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.revision = 0

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(key, value)
        self.revision += 1

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(key)
        self.revision += 1

    def clear(self) -> None:
        super().clear()
        self.revision += 1

    def pop(self, *args: Any) -> Any:
        result = super().pop(*args)
        self.revision += 1
        return result

    def popitem(self) -> Any:
        result = super().popitem()
        self.revision += 1
        return result

    def setdefault(self, key: Any, default: Any = None) -> Any:
        result = super().setdefault(key, default)
        self.revision += 1
        return result

    def update(self, *args: Any, **kwargs: Any) -> None:
        super().update(*args, **kwargs)
        self.revision += 1


class TaskEngine:
    def __init__(self, *, event_capacity: int = 0) -> None:
        self._events = EventBuffer(event_capacity)
        self._snapshots: dict[str, TaskSnapshot] = _SnapshotStore()
        self._snapshots_cache: tuple[TaskSnapshot, ...] | None = None
        self._snapshots_revision: int | None = None
        self._tokens: dict[str, CancellationToken] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self._history: TaskHistory | None = None
        self._subscribers = set()
        self._queue = Queue()

    def configure_history(self, path: Path, *, retention_days: int | None = 180) -> None:
        if retention_days is not None and (type(retention_days) is not int or not 1 <= retention_days <= 36500):
            raise ValueError("任务历史保留天数无效")
        with self._lock:
            self._history = TaskHistory(path)
            try:
                for snapshot in self._history.load(retention_days):
                    self._snapshots.setdefault(snapshot.task_id, snapshot)
            except (OSError, sqlite3.Error, ValueError) as exc:
                _logger.warning("无法读取任务历史：%s", type(exc).__name__)

    def history_page(self, category, before):
        if self._history is None:
            raise RuntimeError("任务历史未启用")
        try:
            return self._history.page(category, before)
        except sqlite3.Error as exc:
            raise RuntimeError("无法读取任务历史，请检查磁盘和目录权限。") from exc

    def forget_archived(self, task_ids):
        with self._lock:
            for task_id in task_ids:
                if task_id in self._snapshots and self._snapshots[task_id].finished_at is not None:
                    self._snapshots.pop(task_id)

    def task_log_path(self, task_id):
        with self._lock:
            if task_id in self._snapshots:
                return self._snapshots[task_id].log_path
        return self._history.log_path(task_id) if self._history else None

    def previous_request(self, key, fingerprint):
        if self._history is None:
            return None
        try:
            previous = self._history.lookup(key)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("无法核对任务历史，请检查磁盘和目录权限后重试。") from exc
        if previous is None:
            return None
        digest, archived = previous
        if digest == fingerprint:
            # A caller receiving an old ID must still be able to poll it via tasks.
            with self._lock:
                if archived.task_id not in self._snapshots:
                    self._snapshots[archived.task_id] = archived
                    self._trim_completed(keep=archived.task_id)
        return digest, archived.task_id

    def _trim_completed(self, *, keep):
        completed = sorted((item for item in self._snapshots.values()
                            if item.finished_at is not None and item.task_id != keep),
                           key=lambda item: item.finished_at)
        for old in completed[:-(HISTORY_LIMIT - 1)]:
            self._snapshots.pop(old.task_id, None)

    def subscribe(self, callback):
        with self._lock:
            self._subscribers.add(callback)

        def unsubscribe():
            with self._lock:
                self._subscribers.discard(callback)

        return unsubscribe

    def _notify(self):
        with self._lock:
            subscribers = tuple(self._subscribers)
        for callback in subscribers:
            try:
                callback()
            except Exception:
                _logger.exception("任务状态订阅回调失败")

    def _save_record(self, snapshot, request=None):
        if self._history is None:
            return
        try:
            self._history.save(snapshot, request)
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            if snapshot.state in {TaskState.CREATED, TaskState.RUNNING}:
                raise RuntimeError("任务记录未能保存，已停止启动。请检查磁盘和目录权限。") from exc
            _logger.warning("无法保存任务历史：%s", type(exc).__name__)
            self._events.publish(TaskEvent(snapshot.task_id, TaskEventKind.LOG,
                                           message="无法保存任务状态，重启后请先核对执行结果。"))

    def record_outputs(self, task_id, outputs):
        with self._lock:
            current = self._snapshots.get(task_id)
            if current is None:
                return
            updated = replace(current, outputs=tuple(dict.fromkeys((*current.outputs, *map(str, outputs)))))
            self._snapshots[task_id] = updated
            self._save_record(updated)
        self._notify()

    @property
    def events(self) -> EventBuffer:
        return self._events

    def queue_info(self, task_id):
        with self._lock:
            ticket = self._queue.jobs.get(task_id)
            return ticket.info() if ticket else {}

    def reprioritize(self, task_id, level):
        rank = priority(level)
        with self._lock:
            if not self._queue.waiting(task_id):
                raise ValueError("只能调整排队中任务的优先级")
            self._queue.jobs[task_id].priority = rank
            self._queue.dispatch()
        self._notify()
        return True

    def start_callable(self, name: str, worker: Worker, *, on_done: DoneCallback | None = None,
                       cancellable: bool = True, source_page: str | None = None, log_path: Path | None = None,
                       replay: dict | None = None, _task_id: str | None = None, tool_id="", action="",
                       resources=None, level="normal", cooperative=False,
                       request: tuple[str, str] | None = None, external_submission: bool | None = None) -> str:
        task_id = _task_id or uuid4().hex
        token = CancellationToken()
        tool_id = tool_id or (replay or {}).get("tool_id", "")
        action = action or (replay or {}).get("action", "")
        if external_submission is None:
            external_submission = is_external_submission(tool_id, action, (replay or {}).get("values") or {})
        ticket = Ticket(resources or Resources(submission=external_submission), priority(level),
                        cooperative and cancellable and not external_submission)

        def pause_check(observed):
            with self._lock:
                changed = observed and ticket.yielding
                if changed:
                    ticket.yielding, ticket.paused = False, True
                    self._queue.dispatch(acknowledged=True)
                requested = ticket.yielding or ticket.paused
            if changed:
                self._notify()
            return requested

        if ticket.can_pause:
            token.pause_check = pause_check
        created = TaskSnapshot(task_id=task_id, name=name, cancellable=cancellable, source_page=source_page,
                               tool_id=tool_id, action=action,
                               log_path=str(log_path) if log_path is not None else None, replay=replay)

        def emit(event: TaskEvent) -> None:
            self._events.publish(event if event.task_id == task_id else replace(event, task_id=task_id))

        def transition(state: TaskState, **changes: Any) -> TaskSnapshot:
            with self._lock:
                current = self._snapshots[task_id]
                if current.state in {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}:
                    return current
                if current.state is TaskState.CANCELLING:
                    if state is TaskState.RUNNING:
                        return current
                    if state is TaskState.SUCCEEDED and not external_submission:
                        state = TaskState.CANCELLED
                        changes = {"message": "任务已取消", "error": TaskCancelled("任务已取消")}
                if state not in ACTIVE_STATES:
                    if changes.get("error") is not None:
                        changes["error_detail"] = error_detail(changes["error"], tool_id=tool_id,
                                                               action=action, stage="worker")
                    changes["finished_at"] = datetime.now()
                    changes["outputs"] = result_paths(changes.get("result"))
                    changes["warnings"] = result_warnings(changes.get("result"))
                elif state is TaskState.RUNNING:
                    changes["started_at"] = datetime.now()
                updated = current.transition(state, **changes)
                self._save_record(updated)
                self._snapshots[task_id] = updated
                if updated.finished_at is not None:
                    self._tokens.pop(task_id, None)
                    self._queue.jobs.pop(task_id, None)
                    self._queue.dispatch()
                    self._trim_completed(keep=task_id)
            emit(TaskEvent(task_id, TaskEventKind.STATE, message=state.value))
            self._notify()
            return updated

        def target() -> None:
            started = False
            try:
                for _ in range(2):
                    if ticket.gate.wait(AGE_SECONDS):
                        break
                    with self._lock:
                        self._queue.dispatch()
                    self._notify()
                ticket.gate.wait()
                token.raise_if_cancelled()
                transition(TaskState.RUNNING)
                token.raise_if_cancelled()
                started = True
                result = worker(token, emit)
                if not external_submission:
                    token.raise_if_cancelled()
            except TaskCancelled as exc:
                final = transition(TaskState.CANCELLED, message=str(exc), error=exc,
                                   pending_verification=started and external_submission)
            except BaseException as exc:
                emit(TaskEvent(task_id, TaskEventKind.ERROR, message=str(exc), payload=exc))
                final = transition(TaskState.FAILED, message=str(exc), error=exc,
                                   pending_verification=started and needs_verification(external_submission, exc))
            else:
                final = transition(TaskState.SUCCEEDED, result=result)
                if final.state is TaskState.SUCCEEDED:
                    emit(TaskEvent(task_id, TaskEventKind.RESULT, payload=result))
            finally:
                with self._lock:
                    self._threads.pop(task_id, None)
            if on_done is not None:
                on_done(final)

        thread = threading.Thread(target=target, name=f"toolbox-task-{task_id[:8]}", daemon=True)
        with self._lock:
            self._save_record(created, request)
            self._snapshots[task_id] = created
            self._tokens[task_id] = token
            self._threads[task_id] = thread
            self._queue.jobs[task_id] = ticket
            self._queue.dispatch()
        emit(TaskEvent(task_id, TaskEventKind.STATE, message=TaskState.CREATED.value))
        self._notify()
        try:
            thread.start()
        except RuntimeError as exc:
            with self._lock:
                self._threads.pop(task_id, None)
            transition(TaskState.FAILED, message="任务线程启动失败", error=exc)
            raise
        return task_id

    def start_process(self, name: str, command: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None, on_done: DoneCallback | None = None, on_output: Callable[[str], None] | None = None, cancellable: bool = True, cooperative: bool = False, source_page: str | None = None, log_path: Path | None = None, replay: dict | None = None) -> str:
        task_id = uuid4().hex

        def worker(token: CancellationToken, emit: Callable[[TaskEvent], None]) -> int:
            def output(line: str) -> None:
                emit(TaskEvent(task_id, TaskEventKind.LOG, message=line))
                if on_output is not None:
                    on_output(line)
            return ProcessRunner().run(list(command), cwd=cwd, env=env, token=token, on_output=output,
                                       cooperative=cooperative).returncode

        return self.start_callable(name, worker, on_done=on_done, cancellable=cancellable,
                                   source_page=source_page, log_path=log_path, replay=replay, _task_id=task_id)

    def cancel(self, task_id: str) -> bool:
        with self._lock:
            snapshot = self._snapshots.get(task_id)
            if (snapshot is None or snapshot.state not in {TaskState.CREATED, TaskState.RUNNING}
                    or not (snapshot.cancellable or self._queue.waiting(task_id))):
                return False
            self._snapshots[task_id] = snapshot.transition(TaskState.CANCELLING)
            token = self._tokens[task_id]
            # Publish the state and signal together: a worker must not observe
            # accepted cancellation while still seeing an uncancelled token.
            token.cancel()
            self._queue.withdraw(task_id)
            self._save_record(self._snapshots[task_id])
        self._events.publish(TaskEvent(task_id, TaskEventKind.STATE, message=TaskState.CANCELLING.value))
        self._notify()
        return True

    def snapshot(self, task_id: str) -> TaskSnapshot:
        with self._lock:
            return self._snapshots[task_id]

    def snapshots(self) -> tuple[TaskSnapshot, ...]:
        with self._lock:
            store = self._snapshots
            if not isinstance(store, _SnapshotStore):
                # 外部整体替换了 _snapshots；重新纳入 revision 追踪。
                store = self._snapshots = _SnapshotStore(store)
            if (self._snapshots_cache is None
                    or self._snapshots_revision != store.revision):
                self._snapshots_cache = tuple(store.values())
                self._snapshots_revision = store.revision
            return self._snapshots_cache

    def active_snapshots(self) -> tuple[TaskSnapshot, ...]:
        return tuple(item for item in self.snapshots() if item.state in ACTIVE_STATES)

    def has_running_tasks(self) -> bool:
        return bool(self.active_snapshots())

    def cancel_waiting(self):
        with self._lock:
            ids = [key for key in self._queue.jobs if self._queue.waiting(key)]
            for key in ids:
                self._tokens[key].cancel()
                self._queue.withdraw(key)

    def shutdown(self, timeout: float = 5.0) -> tuple[TaskSnapshot, ...]:
        self.cancel_waiting()
        for snapshot in self.active_snapshots():
            self.cancel(snapshot.task_id)
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                threads = tuple(self._threads.values())
            if not threads or time.monotonic() >= deadline:
                return self.active_snapshots()
            for thread in threads:
                thread.join(timeout=min(0.1, max(0.0, deadline - time.monotonic())))
