"""Cancellation checkpoints shared by Tk workers and their CLI counterparts."""
from contextvars import ContextVar
import os
from pathlib import Path
from threading import Event, current_thread, main_thread
import time


CANCEL_FILE_ENV = "TOOLBOX_TASK_CANCEL_FILE"
CANCEL_EXIT_CODE = 130
COOPERATIVE_TOOLS = frozenset({
    "daily-pdf-parser", "group-upload", "guangdong-price", "market-table",
    "power-adjust", "power-benefit", "private-batch-upload", "spot-price",
    "summary-upload", "transaction-info", "wps-writer",
})
_check = ContextVar("toolbox_cancellation_check", default=None)


class TaskCancelled(RuntimeError):
    pass


class CancellationToken:
    def __init__(self):
        self._event = Event()
        self.pause_check = None

    @property
    def cancelled(self):
        return self._event.is_set()

    def cancel(self):
        self._event.set()

    def wait(self, timeout=None):
        return self._event.wait(timeout)

    def raise_if_cancelled(self):
        if self.cancelled:
            raise TaskCancelled("任务已取消")


def uses_checkpoints(tool_id, action):
    return tool_id in COOPERATIVE_TOOLS and action in {"run", "update", "predict", "preview", "fetch"}


def run_with_checkpoint(check, run):
    binding = _check.set(check)
    try:
        return run()
    finally:
        _check.reset(binding)


def checkpoint():
    check = _check.get()
    if check is not None:
        check()
    marker = os.environ.get(CANCEL_FILE_ENV)
    if not marker:
        return
    cancel = Path(marker)
    pause = cancel.with_suffix(".pause")
    if current_thread() is main_thread() and pause.exists() and not cancel.exists():
        # Only an explicit checkpoint can lend a slot. Keep all workbook/profile
        # reservations and the original process, including its in-memory progress.
        ack = cancel.with_suffix(".paused")
        try:
            ack.touch()
        except OSError:
            pass
        else:
            while pause.exists() and not cancel.exists():
                time.sleep(0.05)
    if cancel.exists():
        raise TaskCancelled("任务已取消，已完成的写入或上传请查看日志。")
