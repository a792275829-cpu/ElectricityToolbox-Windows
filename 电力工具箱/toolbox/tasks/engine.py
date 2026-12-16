from __future__ import annotations

import threading
import time
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from toolbox_credentials import write_private_json
from toolbox_platform import directory_lock
from toolbox_redaction import redact
from toolbox_task_output import TaskOutput
from ..page_contracts import is_external_submission

from .events import EventBuffer
from .models import CancellationToken, TaskCancelled, TaskEvent, TaskEventKind, TaskSnapshot, TaskState
from .process import ProcessRunner

Worker = Callable[[CancellationToken, Callable[[TaskEvent], None]], Any]
DoneCallback = Callable[[TaskSnapshot], None]
ACTIVE_STATES = frozenset({TaskState.CREATED, TaskState.RUNNING, TaskState.CANCELLING})
HISTORY_LIMIT = 50
_logger = logging.getLogger(__name__)


def safe_replay(tool_id, action, values):
    if action in {"login", "status", "inspect"} or tool_id == "wps-writer":
        return None

    def sensitive(value):
        if isinstance(value, Mapping):
            return any(redact(f'{key}="value"') != f'{key}="value"' or sensitive(item)
                       for key, item in value.items())
        if isinstance(value, (list, tuple)):
            return any(map(sensitive, value))
        return isinstance(value, str) and value != redact(value)

    if sensitive(values):
        return None
    return dict(tool_id=tool_id, action=action, values=json.loads(json.dumps(values, ensure_ascii=False)))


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


def needs_verification(replay, error):
    if not replay or not is_external_submission(replay["tool_id"], replay["action"], replay["values"]):
        return False
    detail = getattr(error, "error_detail", {})
    return not (detail.get("stage") in {"login", "validation"} or getattr(error, "login_kind", None)
                or detail.get("code") in {"input", "dependency"} or isinstance(error, (ValueError, FileNotFoundError)))


def _history_records(path):
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
        return records if isinstance(records, list) else []
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        _logger.warning("无法读取任务历史：%s", type(error).__name__)
        return []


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
        self._history_path: Path | None = None
        self._subscribers = set()

    def configure_history(self, path: Path) -> None:
        with self._lock:
            self._history_path = path
            for record in _history_records(path)[-HISTORY_LIMIT:]:
                try:
                    state = TaskState(record["state"])
                    if state in ACTIVE_STATES:
                        continue
                    snapshot = TaskSnapshot(
                        task_id=record["task_id"], name=record["name"], state=state,
                        message=record.get("message", ""), cancellable=False,
                        source_page=record.get("source_page"), outputs=tuple(record.get("outputs", ())),
                        log_path=record.get("log_path"), replay=record.get("replay"),
                        finished_at=datetime.fromisoformat(record["finished_at"]),
                        pending_verification=bool(record.get("pending_verification")),
                        warnings=tuple(record.get("warnings") or ()),
                    )
                except (KeyError, ValueError, TypeError):
                    continue
                self._snapshots.setdefault(snapshot.task_id, snapshot)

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

    def _save_record(self, snapshot):
        if self._history_path is None or snapshot.finished_at is None:
            return
        record = dict(task_id=snapshot.task_id, name=redact(snapshot.name), state=snapshot.state.value,
                      message=redact(snapshot.message)[:4000], source_page=snapshot.source_page,
                      outputs=list(snapshot.outputs), log_path=snapshot.log_path, replay=snapshot.replay,
                      finished_at=snapshot.finished_at.isoformat())
        if snapshot.pending_verification:
            record["pending_verification"] = True
        if snapshot.warnings:
            record["warnings"] = [redact(value) for value in snapshot.warnings]
        path = self._history_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            deadline = time.monotonic() + 2
            while True:
                try:
                    with directory_lock(path.parent):
                        records = {item["task_id"]: item for item in _history_records(path)
                                   if isinstance(item, dict) and isinstance(item.get("task_id"), str)}
                        records[snapshot.task_id] = record
                        ordered = sorted(records.values(), key=lambda item: item.get("finished_at", ""))
                        write_private_json(path, ordered[-HISTORY_LIMIT:])
                    return
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.025)
        except OSError as error:
            _logger.warning("无法保存任务历史：%s", type(error).__name__)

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

    def start_callable(self, name: str, worker: Worker, *, on_done: DoneCallback | None = None, cancellable: bool = True, source_page: str | None = None, log_path: Path | None = None, replay: dict | None = None, _task_id: str | None = None) -> str:
        task_id = _task_id or uuid4().hex
        token = CancellationToken()
        external_submission = bool(replay and is_external_submission(
            replay.get("tool_id"), replay.get("action"), replay.get("values") or {},
        ))
        created = TaskSnapshot(task_id=task_id, name=name, cancellable=cancellable, source_page=source_page,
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
                    changes["finished_at"] = datetime.now()
                    changes["outputs"] = result_paths(changes.get("result"))
                    changes["warnings"] = result_warnings(changes.get("result"))
                elif state is TaskState.RUNNING:
                    changes["started_at"] = datetime.now()
                updated = current.transition(state, **changes)
                self._snapshots[task_id] = updated
                if updated.finished_at is not None:
                    self._save_record(updated)
                    self._tokens.pop(task_id, None)
                    completed = sorted((item for item in self._snapshots.values() if item.finished_at is not None),
                                       key=lambda item: item.finished_at)
                    for old in completed[:-HISTORY_LIMIT]:
                        self._snapshots.pop(old.task_id, None)
            emit(TaskEvent(task_id, TaskEventKind.STATE, message=state.value))
            self._notify()
            return updated

        def target() -> None:
            started = False
            try:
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
                                   pending_verification=needs_verification(replay, exc))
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
            self._snapshots[task_id] = created
            self._tokens[task_id] = token
            self._threads[task_id] = thread
        emit(TaskEvent(task_id, TaskEventKind.STATE, message=TaskState.CREATED.value))
        self._notify()
        thread.start()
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
            if snapshot is None or snapshot.state not in {TaskState.CREATED, TaskState.RUNNING} or not snapshot.cancellable:
                return False
            self._snapshots[task_id] = snapshot.transition(TaskState.CANCELLING)
            token = self._tokens[task_id]
            # Publish the state and signal together: a worker must not observe
            # accepted cancellation while still seeing an uncancelled token.
            token.cancel()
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

    def shutdown(self, timeout: float = 5.0) -> tuple[TaskSnapshot, ...]:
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
