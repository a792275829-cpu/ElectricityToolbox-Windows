from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from typing import Any
from shared.common.cancellation import CancellationToken, TaskCancelled


class TaskState(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    CANCELLING = "cancelling"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


ACTIVE_STATES = frozenset({TaskState.CREATED, TaskState.RUNNING, TaskState.CANCELLING})
_TRANSITIONS = {
    TaskState.CREATED: {TaskState.RUNNING, TaskState.CANCELLING, TaskState.CANCELLED, TaskState.FAILED},
    TaskState.RUNNING: {TaskState.CANCELLING, TaskState.SUCCEEDED, TaskState.CANCELLED, TaskState.FAILED},
    # A submission may have completed before the cancellation checkpoint.
    TaskState.CANCELLING: {TaskState.SUCCEEDED, TaskState.CANCELLED, TaskState.FAILED},
}


class TaskEventKind(str, Enum):
    STATE = "state"
    LOG = "log"
    PROGRESS = "progress"
    RESULT = "result"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class TaskEvent:
    task_id: str
    kind: TaskEventKind
    message: str = ""
    progress: float | None = None
    payload: Any = None
    created_at: datetime = field(default_factory=datetime.now)


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    task_id: str
    name: str
    state: TaskState = TaskState.CREATED
    progress: float | None = None
    message: str = ""
    result: Any = None
    error: BaseException | None = None
    cancellable: bool = True
    source_page: str | None = None
    outputs: tuple[str, ...] = ()
    log_path: str | None = None
    replay: dict | None = None
    finished_at: datetime | None = None
    started_at: datetime | None = None
    pending_verification: bool = False
    warnings: tuple[str, ...] = ()
    created_at: datetime | None = field(default_factory=datetime.now)
    tool_id: str = ""
    action: str = ""
    error_detail: dict | None = None

    def transition(self, state: TaskState, **changes: Any) -> "TaskSnapshot":
        if state not in _TRANSITIONS.get(self.state, ()):
            raise ValueError(f"无效任务状态变更：{self.state.value} → {state.value}")
        return replace(self, state=state, **changes)
