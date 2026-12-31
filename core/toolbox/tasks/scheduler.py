"""Service scheduling policy shared with the native service_queue implementation."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import threading
import time

PRIORITIES = ("low", "normal", "high")
LIMIT, HEAVY_LIMIT, AGE_SECONDS = 3, 2, 120
_HEAVY = {"trade-analysis", "section-analysis", "guangdong-price", "market-report", "report",
          "summary-upload", "daily-pdf-parser"}
_PATHS = {"workbook", "day_report", "previous_report", "d2_report", "template_report", "output_path",
          "output_file", "input_dir", "output_dir", "output_root", "prediction_output_dir"}


def priority(value):
    if value not in PRIORITIES:
        raise ValueError("任务优先级无效")
    return PRIORITIES.index(value)


@dataclass
class Resources:
    paths: set[Path] = field(default_factory=set)
    profile: bool = False
    units: set[str] = field(default_factory=set)
    submission: bool = False
    heavy: bool = False
    implicit_workbooks: bool = False

    @classmethod
    def for_task(cls, workspace, tool, action, values, submission):
        resources = cls(profile=tool in {"summary-upload", "private-batch-upload"}, submission=submission)
        if action == "login":
            return resources
        resources.heavy = tool in _HEAVY
        resources.implicit_workbooks = tool == "wps-writer"
        if unit := str(values.get("unit", "")).strip().lower():
            resources.units.add(unit)
        for key, unit in (("guihu_selected", "归湖"), ("tuolian_selected", "鮀莲"), ("haifeng_selected", "海风")):
            if values.get(key) is True:
                resources.units.add(unit)
        paths = list(values.get("files") or ())
        for key, value in values.items():
            if key in _PATHS or key.endswith("_workbook"):
                if key.endswith("_workbook") and values.get(key[:-9] + "_selected") is False:
                    continue
                paths.append(value)
        resources.paths = {(workspace / Path(str(p).strip()).expanduser()).resolve()
                           for p in paths if p and str(p).strip()}
        return resources

    def conflict(self, other):
        if not self.units.isdisjoint(other.units):
            return "同一单元正在使用"
        if self.profile and other.profile:
            return "上传登录环境正在使用"
        if ((self.implicit_workbooks and other.paths) or (other.implicit_workbooks and self.paths)
                or not self.paths.isdisjoint(other.paths)
                or any(p in other.paths for a in self.paths for p in a.parents)
                or any(p in self.paths for b in other.paths for p in b.parents)):
            return "工作簿或目录正在使用"
        if self.submission and other.submission:
            return "等待外部提交完成"
        return ""


@dataclass(eq=False)
class Ticket:
    resources: Resources
    priority: int
    can_pause: bool
    gate: threading.Event = field(default_factory=threading.Event)
    added: float = field(default_factory=time.monotonic)
    yielding: bool = False
    paused: bool = False
    position: int = 0
    reason: str = ""

    def rank(self):
        return min(2, self.priority + int((time.monotonic() - self.added) // AGE_SECONDS))

    def info(self):
        return dict(priority=PRIORITIES[self.priority], queue_position=self.position,
                    wait_reason=self.reason, paused=self.paused, pausing=self.yielding)


class Queue:
    """All mutations run under the engine lock. Only the event wait runs outside it."""

    def __init__(self):
        self.jobs = {}

    def waiting(self, key):
        return key in self.jobs and not self.jobs[key].gate.is_set()

    def withdraw(self, key):
        if self.waiting(key):
            self.jobs.pop(key).gate.set()

    def dispatch(self, *, acknowledged=False):
        held = [t for t in self.jobs.values() if t.gate.is_set()]
        active = [t for t in held if not t.paused]
        pending = sorted((t for t in self.jobs.values() if not t.gate.is_set()), key=Ticket.rank, reverse=True)
        paused = next((t for t in held if t.paused), None)

        def heavy_full(job):
            return job.resources.heavy and sum(t.resources.heavy for t in active) >= HEAVY_LIMIT

        def resume():
            if paused and paused.paused and len(active) < LIMIT and not heavy_full(paused):
                paused.paused = False
                active.append(paused)

        if not acknowledged:
            resume()
        reserved = []
        victim = None
        position = 0
        for job in pending:
            conflict = next((s for t in held if (s := job.resources.conflict(t.resources))), "")
            if not conflict and any(job.resources.conflict(t.resources) for t in reserved):
                conflict = "等待更早的任务"
            full = heavy_full(job)
            if not conflict and len(active) < LIMIT and not full:
                job.position, job.reason = 0, ""
                job.can_pause &= job.rank() < 2
                held.append(job)
                active.append(job)
                job.gate.set()
                if acknowledged:
                    resume()
                continue
            if job.rank() == 2:
                reserved.append(job)
                if not victim and not conflict and not paused:
                    victim = min((t for t in held if (t.can_pause or t.yielding) and t.priority < 2
                                  and (not full or t.resources.heavy)), key=lambda t: t.priority, default=None)
            position += 1
            job.position = position
            job.reason = conflict or ("等待计算名额" if full else "等待运行名额")
        if acknowledged:
            resume()
        for t in held:
            t.yielding = t is victim
            if t.yielding:
                t.can_pause = False
