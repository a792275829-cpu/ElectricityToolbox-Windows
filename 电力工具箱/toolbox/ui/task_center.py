from __future__ import annotations

import tkinter as tk
import threading
from pathlib import Path
from tkinter import messagebox, ttk

from toolbox_platform import open_path, windows_high_contrast
from toolbox_ui_palette import ACCENT, ERROR, MUTED, SUCCESS, WARNING

from ..runtime import TaskRegistry
from ..tasks import TaskState


TASK_STATE_LABELS = {
    TaskState.CREATED: ("· 等待", MUTED),
    TaskState.RUNNING: ("● 运行中", ACCENT),
    TaskState.CANCELLING: ("◐ 取消中", WARNING),
    TaskState.SUCCEEDED: ("✓ 已完成", SUCCESS),
    TaskState.FAILED: ("✗ 失败", ERROR),
    TaskState.CANCELLED: ("· 已取消", MUTED),
}


class TaskCenter(ttk.Frame):
    def __init__(self, parent: tk.Misc, registry: TaskRegistry, *, open_page=None, retry_task=None) -> None:
        super().__init__(parent, padding=12)
        self.registry = registry
        self.open_page = open_page
        self.retry_task = retry_task
        self._owner = threading.get_ident()
        self._dirty = threading.Event()
        self._high_contrast = windows_high_contrast()
        ttk.Label(self, text="任务中心", style="PanelTitle.TLabel").pack(anchor="w", pady=(0, 8))
        # 列表本身随右栏伸展（expand=True）；height 只决定请求高度。Windows 屏幕
        # 较矮时压低请求高度，让"清能账号/运行诊断"始终完整可见而不是整栏滚动。
        rows = 4
        results = ttk.Frame(self)
        results.pack(fill="both", expand=True)
        self.listbox = tk.Listbox(results, width=24, height=rows, borderwidth=0, activestyle="none", exportselection=False)
        results.columnconfigure(0, weight=1)
        results.rowconfigure(0, weight=1)
        self.listbox.grid(row=0, column=0, sticky="nsew")
        self.horizontal = ttk.Scrollbar(results, orient="horizontal", command=self.listbox.xview)
        self.horizontal.grid(row=1, column=0, sticky="ew")
        self.horizontal.grid_remove()
        self.listbox.configure(xscrollcommand=self._sync_horizontal)
        self.listbox.bind("<Double-Button-1>", self._open_selected)
        self.listbox.bind("<Return>", self._open_selected)
        self.scrollbar = ttk.Scrollbar(results, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=self.scrollbar.set)
        self.empty_label = ttk.Label(self.listbox, text="暂无运行记录", style="CardMuted.TLabel", justify="center")
        self.listbox.bind("<<ListboxSelect>>", self._sync_cancel_state)
        self.cancel_button = ttk.Button(self, text="取消选中任务", command=self.cancel_selected, style="Quiet.TButton")
        self.cancel_button.pack(fill="x", pady=(10, 0))
        actions = ttk.Frame(self)
        actions.pack(fill="x", pady=(4, 0))
        self.retry_button = ttk.Button(actions, text="重试", command=self._retry_selected, style="Quiet.TButton")
        self.retry_button.pack(side="left")
        self.output_button = ttk.Menubutton(actions, text="结果")
        self.output_menu = tk.Menu(self.output_button, tearoff=False)
        self.output_button.configure(menu=self.output_menu)
        self.output_button.pack(side="left", padx=4)
        self.log_button = ttk.Button(actions, text="日志", command=self._open_log, style="Quiet.TButton")
        self.log_button.pack(side="left")
        self._task_ids: list[str] = []
        self._rendered_rows: tuple | None = None
        self._after_id: str | None = None
        self._subscription = registry.subscribe(self._state_changed)
        self._refresh()

    def _state_changed(self):
        self._dirty.set()
        if threading.get_ident() == self._owner:
            if self._after_id is not None:
                self.after_cancel(self._after_id)
            self._after_id = self.after_idle(self._check_changes)

    def _check_changes(self, _event=None):
        self._after_id = None
        if self._dirty.is_set() or not self.registry.active_snapshots():
            self._dirty.clear()
            self._refresh()
        else:
            self._schedule_active_check()

    def _schedule_active_check(self):
        if self.registry.active_snapshots():
            self._after_id = self.after(500, self._check_changes)

    def _refresh(self) -> None:
        if self._after_id is not None:
            self.after_cancel(self._after_id)
            self._after_id = None
        snapshots = self.registry.snapshots()
        rows = tuple((item.task_id, item.state, item.name, item.cancellable, item.outputs) for item in snapshots)
        if rows == self._rendered_rows:
            self._schedule_active_check()
            return
        self._rendered_rows = rows
        selection = self.listbox.curselection()
        selected_id = (
            self._task_ids[selection[0]]
            if selection and selection[0] < len(self._task_ids)
            else None
        )
        self._task_ids = [item.task_id for item in snapshots]
        self.listbox.delete(0, "end")
        for item in snapshots:
            label, color = TASK_STATE_LABELS[item.state]
            self.listbox.insert("end", f"{label}  {item.name}")
            if not self._high_contrast:
                self.listbox.itemconfigure("end", foreground=color)
        self.listbox.configure(height=max(1, min(5, len(snapshots))))
        if len(snapshots) > 5:
            self.scrollbar.grid(row=0, column=1, sticky="ns")
        else:
            self.scrollbar.grid_remove()
        if snapshots:
            self.empty_label.place_forget()
        else:
            self.empty_label.place(relx=.5, rely=.5, anchor="center")
        if selected_id in self._task_ids:
            self.listbox.selection_set(self._task_ids.index(selected_id))
        self._sync_cancel_state()
        self._schedule_active_check()

    def _sync_horizontal(self, first, last) -> None:
        self.horizontal.set(first, last)
        if float(first) == 0 and float(last) == 1:
            self.horizontal.grid_remove()
        else:
            self.horizontal.grid()

    def _selected_task(self):
        selected = self.listbox.curselection()
        if selected and selected[0] < len(self._task_ids):
            return self.registry.snapshot(self._task_ids[selected[0]])
        return None

    def _open_selected(self, event) -> None:
        task = self._selected_task()
        if event.type == tk.EventType.ButtonPress:
            index = self.listbox.nearest(event.y)
            bounds = self.listbox.bbox(index)
            if not bounds or index >= len(self._task_ids) or not bounds[1] <= event.y < bounds[1] + bounds[3]:
                return
            task = self.registry.snapshot(self._task_ids[index])
        if task and task.source_page and self.open_page is not None:
            self.open_page(task.source_page)

    def _sync_cancel_state(self, _event=None) -> None:
        snapshot = self._selected_task()
        enabled = snapshot and snapshot.cancellable and snapshot.state in {
            TaskState.CREATED,
            TaskState.RUNNING,
        }
        state = "normal" if enabled else "disabled"
        if str(self.cancel_button.cget("state")) != state:
            self.cancel_button.configure(state=state)
        can_retry = (snapshot and snapshot.replay and self.retry_task is not None
                     and snapshot.state in {TaskState.FAILED, TaskState.CANCELLED})
        self.retry_button.configure(state="normal" if can_retry else "disabled")
        self.log_button.configure(state="normal" if snapshot and snapshot.log_path else "disabled")
        outputs = snapshot.outputs if snapshot else ()
        self.output_menu.delete(0, "end")
        for value in outputs:
            path = Path(value)
            self.output_menu.add_command(label=path.name, command=lambda item=path: self._open_path(item))
        self.output_button.configure(state="normal" if outputs else "disabled")

    def _open_path(self, path):
        try:
            open_path(Path(path))
        except OSError:
            messagebox.showerror("无法打开文件", f"请检查文件是否仍然存在。\n{path}", parent=self)

    def _open_log(self):
        snapshot = self._selected_task()
        if snapshot and snapshot.log_path:
            self._open_path(snapshot.log_path)

    def _retry_selected(self):
        snapshot = self._selected_task()
        if (snapshot and snapshot.replay and self.retry_task is not None
                and snapshot.state in {TaskState.FAILED, TaskState.CANCELLED}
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
