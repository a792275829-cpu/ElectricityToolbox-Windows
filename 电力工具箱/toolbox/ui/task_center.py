from __future__ import annotations

import tkinter as tk
import threading
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

from toolbox_choices import SegmentedGroup
from toolbox_log_console import plain_error_summary
from toolbox_platform import open_path, windows_high_contrast
from toolbox_redaction import redact
from toolbox_task_output import TaskOutput
from toolbox_ui_palette import ACCENT, ERROR, MUTED, SUCCESS, WARNING

from ..runtime import TaskRegistry
from ..tasks import TaskState, classify_error
from .file_list import compact_table
from .tokens import DETAIL_CARD_PAD, SP_1, SP_2, SP_3, fit_text, px, wrap_to_width


TASK_STATE_LABELS = {
    TaskState.CREATED: ("· 等待", MUTED),
    TaskState.RUNNING: ("● 运行中", ACCENT),
    TaskState.CANCELLING: ("◐ 取消中", WARNING),
    TaskState.SUCCEEDED: ("✓ 已完成", SUCCESS),
    TaskState.FAILED: ("✗ 失败", ERROR),
    TaskState.CANCELLED: ("· 已取消", MUTED),
}
ACTIVE_STATES = {TaskState.CREATED, TaskState.RUNNING, TaskState.CANCELLING}


def task_warnings(snapshot):
    if snapshot.warnings:
        return snapshot.warnings
    result = snapshot.result
    if isinstance(result, TaskOutput):
        return result.warnings
    return tuple(result.get("warnings") or ()) if isinstance(result, dict) else ()


def can_retry_task(snapshot) -> bool:
    replay = snapshot.replay or {}
    if snapshot.state not in {TaskState.FAILED, TaskState.CANCELLED}:
        return False
    return (not snapshot.pending_verification and replay.get("action") == "preview"
            and replay.get("tool_id") in {"market-table", "power-benefit"})


def task_label(snapshot):
    if snapshot.pending_verification:
        return "⚠ 待核实", WARNING
    if snapshot.state is TaskState.SUCCEEDED and task_warnings(snapshot):
        tool = (snapshot.replay or {}).get("tool_id")
        return "⚠ " + {"market-table": "有跳过", "trade-analysis": "部分完成"}.get(tool, "有提示"), WARNING
    return TASK_STATE_LABELS[snapshot.state]


class TaskCenter(ttk.Frame):
    def __init__(self, parent: tk.Misc, registry: TaskRegistry, *, open_page=None, retry_task=None,
                 counts=None, show_title=True, compact_empty=False, on_summary=None) -> None:
        super().__init__(parent, padding=px(parent, SP_2 if compact_empty else SP_3), style="Panel.TFrame")
        self.registry = registry
        self.open_page = open_page
        self.retry_task = retry_task
        self.counts = counts
        self.on_summary = on_summary
        self._compact_empty = compact_empty
        self._seen = set()
        self._history_ids = None
        self._owner = threading.get_ident()
        self._high_contrast = windows_high_contrast()
        if show_title:
            ttk.Label(self, text="任务中心", style="PanelTitle.TLabel").pack(anchor="w", pady=(0, 8))
        self.filter_var = tk.StringVar(self, value="all")
        self._filters = SegmentedGroup(self, variable=self.filter_var,
                                       choices=(("all", "全部"), ("active", "运行中"), ("attention", "需关注")))
        self._filters.pack(fill="x", pady=(0, px(self, SP_2)))
        self.filter_buttons = self._filters.buttons
        for button in self.filter_buttons:
            button.configure(style="Rail.Segment.TRadiobutton")
        self.filter_var.trace_add("write", lambda *_args: self._refresh())
        self._results = results = ttk.Frame(self, style="Panel.TFrame")
        results.pack(fill="both", expand=True)
        self._compact_empty_label = ttk.Label(self, text="暂无运行记录", style="PopoverEmpty.TLabel", justify="center")
        self.table = compact_table(results, (
            ("status", "状态", 78, False, "w"),
            ("tool", "工具名称", 112, True, "w"),
            ("elapsed", "耗时", 48, False, "e"),
        ), height=2, style="TaskCenter.Treeview")
        if not self._high_contrast:
            for tag, color in (("running", ACCENT), ("succeeded", SUCCESS), ("warning", WARNING),
                               ("failed", ERROR), ("muted", MUTED)):
                self.table.tag_configure(tag, foreground=color)
        self._auto_selection = None
        self.table.bind("<Double-Button-1>", self._open_selected)
        self.table.bind("<Return>", self._open_selected)
        self.table.bind("<ButtonRelease-1>", self._acknowledge_selection, add="+")
        self.table.bind("<<TreeviewSelect>>", self._view_selection)
        self.empty_label = ttk.Label(self.table, style="CardMuted.TLabel", justify="center")
        self.selection_actions = ttk.Frame(self, style="DetailCard.TFrame", padding=px(self, DETAIL_CARD_PAD))
        self.title_var = tk.StringVar(self)
        self.detail_var = tk.StringVar(self)
        title = ttk.Label(self.selection_actions, textvariable=self.title_var, style="DetailCard.TLabel", justify="left")
        title.pack(fill="x")
        wrap_to_width(title, self.selection_actions, inset=px(self, DETAIL_CARD_PAD * 2))
        self.detail = ttk.Label(self.selection_actions, style="DetailCard.TLabel", justify="left")
        self.detail.pack(fill="x", pady=(px(self, SP_1), 0))
        self._detail_fit = None
        self.selection_actions.bind("<Configure>", self._fit_detail, add="+")
        self.detail_var.trace_add("write", self._fit_detail)
        actions = self.actions = ttk.Frame(self.selection_actions, style="DetailCard.TFrame", relief="flat")
        actions.pack(fill="x", pady=(px(self, SP_1), 0))
        self.source_button = ttk.Button(actions, text="返回所属工具", command=self._open_selected,
                                        style="Quiet.TButton")
        self.cancel_button = ttk.Button(actions, text="取消任务", command=self.cancel_selected,
                                        style="Danger.TButton")
        self.retry_button = ttk.Button(actions, text="重试", command=self._retry_selected, style="Quiet.TButton")
        self.output_button = ttk.Menubutton(actions, text="结果")
        self.output_menu = tk.Menu(self.output_button, tearoff=False)
        self.output_button.configure(menu=self.output_menu)
        self.single_output_button = ttk.Button(actions, text="打开结果", style="Quiet.TButton")
        self.log_button = ttk.Button(actions, text="查看日志", command=self._open_log, style="Quiet.TButton")
        self._detail_snapshot = None
        self._task_ids: list[str] = []
        self._rendered_rows: dict | None = None
        self._after_id: str | None = None
        self._subscription = registry.subscribe(self._state_changed)
        self._refresh()

    def _state_changed(self):
        if threading.get_ident() == self._owner:
            if self._after_id is not None:
                self.after_cancel(self._after_id)
            self._after_id = self.after_idle(self._check_changes)

    def _check_changes(self, _event=None):
        self._after_id = None
        self._refresh()

    def _schedule_active_check(self):
        if self.registry.active_snapshots():
            self._after_id = self.after(500, self._check_changes)

    def _refresh(self) -> None:
        if self._after_id is not None:
            self.after_cancel(self._after_id)
            self._after_id = None
        unique = {item.task_id: item for item in self.registry.snapshots()}
        active = [item for item in unique.values() if item.state in ACTIVE_STATES]
        history = sorted((item for item in unique.values() if item.state not in ACTIVE_STATES),
                         key=lambda item: item.finished_at or datetime.min, reverse=True)[:50]
        history_ids = {item.task_id for item in history}
        self._seen.intersection_update(history_ids)
        flagged = [item for item in active + history
                   if item.state is TaskState.FAILED or item.pending_verification or task_warnings(item)]
        attention = sum(item.task_id not in self._seen for item in flagged)
        for button, label, count in zip(self.filter_buttons, ("全部", "运行中", "需关注"),
                                        (len(active) + len(history), len(active), len(flagged))):
            text = f"{label} ({count})"
            if button.cget("text") != text:
                button.configure(text=text)
        mode = self.filter_var.get()
        snapshots = {"all": active + history, "active": active, "attention": flagged}[mode]
        if self.counts is not None:
            counts = f"运行中 {len(active)} · 需关注 {attention}"
            if self.counts.get() != counts:
                self.counts.set(counts)
        completed = self._history_ids is not None and bool(history_ids - self._history_ids)
        self._history_ids = history_ids
        if self.on_summary is not None:
            recent = ""
            if history:
                item = history[0]
                ended = item.finished_at.strftime("%H:%M") if item.finished_at else ""
                recent = redact(f"最近一次 · {item.source_page or item.name} · {task_label(item)[0]} {ended}").rstrip()
            self.on_summary(len(active), attention, recent, completed=completed)
        now = datetime.now()
        def task_time(item):
            seconds = int(((item.finished_at or now) - item.started_at).total_seconds()) if item.started_at else 0
            minutes, seconds = divmod(max(0, seconds), 60)
            return f"{minutes:02d}:{seconds:02d}"

        tags = {ACCENT: "running", SUCCESS: "succeeded", WARNING: "warning", ERROR: "failed", MUTED: "muted"}
        rows = {}
        for item in snapshots:
            label, color = task_label(item)
            rows[item.task_id] = (label, redact(item.source_page or item.name), task_time(item), tags[color])
        ids = list(rows)
        if rows != self._rendered_rows or ids != self._task_ids:
            previous = self._rendered_rows or {}
            selected = self.table.selection()
            removed = set(previous) - set(rows)
            if removed:
                self.table.delete(*removed)
            for index, (task_id, row) in enumerate(rows.items()):
                values, tag = row[:3], row[3:]
                if task_id not in previous:
                    self.table.insert("", index, iid=task_id, values=values, tags=tag)
                elif previous[task_id] != row:
                    self.table.item(task_id, values=values, tags=tag)
                if self.table.index(task_id) != index:
                    self.table.move(task_id, "", index)
            self._task_ids = ids
            self._rendered_rows = rows
            if ids and (not selected or selected[0] not in rows):
                self._auto_selection = ids[0]
                self.table.selection_set(ids[0])
                self.table.focus(ids[0])
                self.table.see(ids[0])
        self._has_any_records = bool(active or history)
        if self._compact_empty and not self._has_any_records:
            self._filters.pack_forget()
            self._results.pack_forget()
            self.selection_actions.pack_forget()
            self._compact_empty_label.pack(expand=True, pady=px(self, SP_3))
        else:
            if self._compact_empty_label.winfo_manager():
                self._compact_empty_label.pack_forget()
            if not self._filters.winfo_manager():
                self._filters.pack(fill="x", pady=(0, px(self, SP_2)))
            if not self._results.winfo_manager():
                self._results.pack(fill="both", expand=True)
        if snapshots:
            self.empty_label.place_forget()
        else:
            self.empty_label.configure(text={"all": "暂无运行记录", "active": "当前没有运行中的任务",
                                             "attention": "暂无需要关注的异常任务"}[mode])
            self.empty_label.place(relx=.5, rely=.5, anchor="center")
        self._sync_cancel_state()
        self._schedule_active_check()

    def has_records(self) -> bool:
        return bool(getattr(self, "_has_any_records", False))

    def _selected_task(self):
        selected = self.table.selection()
        return self.registry.snapshot(selected[0]) if selected else None

    def _view_selection(self, _event=None):
        selection = self.table.selection()
        if selection and selection[0] == self._auto_selection:
            self._auto_selection = None
            return
        self._acknowledge_selection()

    def _acknowledge_selection(self, _event=None):
        snapshot = self._selected_task()
        if snapshot and snapshot.state not in ACTIVE_STATES and snapshot.task_id not in self._seen:
            self._seen.add(snapshot.task_id)
            self._refresh()
        else:
            self._sync_cancel_state()

    def _open_selected(self, event=None):
        task = self._selected_task()
        if event is not None and event.type == tk.EventType.ButtonPress:
            task_id = self.table.identify_row(event.y)
            task = self.registry.snapshot(task_id) if task_id else None
        if task and task.source_page and self.open_page is not None:
            self._acknowledge_selection()
            self.open_page(task.source_page)
        return "break"

    @staticmethod
    def _task_summary(task):
        if task.pending_verification:
            return "请到目标系统核对本次操作是否已提交，再决定后续操作。"
        if task.state is TaskState.FAILED:
            error = classify_error(task.error or RuntimeError(task.message))
            reason = plain_error_summary(error.summary, fallback="查看日志定位原因")
            return " · ".join(filter(None, (reason, error.advice)))
        warnings = task_warnings(task)
        if warnings:
            return f"{warnings[0]} · 共 {len(warnings)} 条提示"
        if task.outputs:
            return f"已完成 · 输出 {len(task.outputs)} 个文件"
        return task.message or task_label(task)[0]

    def _sync_cancel_state(self, _event=None):
        snapshot = self._selected_task()
        if snapshot == self._detail_snapshot:
            return
        self._detail_snapshot = snapshot
        if snapshot is None:
            self.selection_actions.pack_forget()
            self.detail_var.set("")
            return
        self.selection_actions.pack(fill="x", pady=(px(self, SP_2), 0))
        label = task_label(snapshot)[0]
        timing = snapshot.finished_at.strftime("%H:%M") if snapshot.finished_at else ""
        if snapshot.state in ACTIVE_STATES and snapshot.progress is not None:
            timing = f"{max(0, min(100, round(snapshot.progress * 100)))}%"
        names = (snapshot.source_page, snapshot.name) if snapshot.source_page != snapshot.name else (snapshot.name,)
        self.title_var.set(redact(" · ".join(filter(None, (label, *names, timing)))))
        self.detail_var.set(redact(" ".join(self._task_summary(snapshot).split())))
        self.output_menu.delete(0, "end")
        outputs = snapshot.outputs if snapshot.state is TaskState.SUCCEEDED else ()
        for value in outputs:
            path = Path(value)
            self.output_menu.add_command(label=redact(path.name), command=lambda item=path: self._open_path(item))
        if len(outputs) == 1:
            self.single_output_button.configure(command=lambda: self._open_path(outputs[0]))
        buttons = (
            (self.source_button, snapshot.source_page and self.open_page is not None),
            (self.cancel_button, snapshot.cancellable and snapshot.state in {TaskState.CREATED, TaskState.RUNNING}),
            (self.single_output_button, len(outputs) == 1),
            (self.output_button, len(outputs) > 1),
            (self.log_button, snapshot.log_path),
            (self.retry_button, self.retry_task is not None and can_retry_task(snapshot)),
        )
        index = 0
        for button, visible in buttons:
            button.state(["!disabled" if visible else "disabled"])
            if visible:
                button.grid(row=index // 2, column=index % 2, sticky="w")
                index += 1
            else:
                button.grid_remove()

    def _fit_detail(self, *_args):
        width = max(1, self.selection_actions.winfo_width() - px(self, DETAIL_CARD_PAD * 2 + 2))
        content = self.detail_var.get()
        if self._detail_fit == (width, content):
            return
        self._detail_fit = (width, content)
        text = fit_text(self.detail, content, width, lines=3)
        if text != self.detail.cget("text"):
            self.detail.configure(text=text)

    def _open_path(self, path):
        try:
            open_path(Path(path))
        except OSError:
            path = Path(path)
            if path.parent.is_dir() and messagebox.askyesno(
                "无法打开文件", f"无法打开 {path.name}。打开所在目录？", default=messagebox.NO, parent=self,
            ):
                try:
                    open_path(path.parent)
                except OSError:
                    messagebox.showerror("无法打开目录", "请检查目录访问权限。", parent=self)
            else:
                messagebox.showerror("结果文件", f"请核对结果文件位置。\n{path}", parent=self)

    def _open_log(self):
        snapshot = self._selected_task()
        if snapshot and snapshot.log_path:
            self._open_path(snapshot.log_path)

    def _retry_selected(self):
        snapshot = self._selected_task()
        if (snapshot and self.retry_task is not None and can_retry_task(snapshot)
                and messagebox.askyesno("确认重试", f"使用原参数重试“{snapshot.name}”？请先核对上次运行结果。",
                                        default=messagebox.NO, parent=self)):
            try:
                self.retry_task(snapshot)
            except (ValueError, OSError, RuntimeError) as error:
                messagebox.showerror("无法重试任务", str(error), parent=self)

    def cancel_selected(self) -> None:
        task = self._selected_task()
        if not task or not task.cancellable or task.state not in {TaskState.CREATED, TaskState.RUNNING}:
            return
        if messagebox.askyesno("确认取消任务", f"取消正在执行的任务“{task.name}”？", default="no", parent=self):
            self.registry.cancel(task.task_id)
            self._sync_cancel_state()

    def destroy(self) -> None:
        self._subscription()
        if self._after_id is not None:
            try: self.after_cancel(self._after_id)
            except tk.TclError: pass
        super().destroy()
