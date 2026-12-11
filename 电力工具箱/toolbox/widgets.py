from __future__ import annotations

import os
import queue
import threading
import inspect
import traceback
import shlex
from datetime import datetime
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from toolbox_ui_palette import FORM_PADDING
from toolbox_task_output import TaskOutput, capture_task_output
from typing import Callable, TypeVar

from toolbox_log_console import LogConsole, plain_error_summary
from toolbox_platform import open_path
from toolbox_cancellation import run_with_checkpoint, uses_checkpoints

from .catalog import default_catalog
from .runtime import TaskRegistry, utf8_environment
from .tasks import ProcessRunner, TaskSnapshot, TaskState, classify_error
from .tasks.errors import RemoteTaskError


T = TypeVar("T")


class ToolPage(ttk.Frame):
    def start_login(self):
        from .commands import login
        command = login(self.paths, self.tool_id)
        self.run_process(command, cwd=self.paths.workspace, action="login", status="正在打开登录窗口...")

    def _save_login_draft(self, action):
        from .page_contracts import requires_qingneng
        values = {key: getattr(self, key).get() for key in ("mode", "fetch_data") if hasattr(self, key)}
        if not requires_qingneng(getattr(self, "tool_id", None), action, values):
            return True
        panel = getattr(self.winfo_toplevel(), "credentials_panel", None)
        if panel is not None and not panel.save_if_dirty():
            messagebox.showwarning("账号尚未保存", panel.status_var.get(), parent=self)
            return False
        return True

    def __init__(
        self,
        parent: tk.Misc,
        *,
        registry: TaskRegistry,
        title: str = "",
        description: str = "",
        expand_content: bool = False,
        actions_below_content: bool = False,
    ) -> None:
        super().__init__(parent, padding=18)
        self.registry = registry
        self.source_page: str | None = None
        self.busy = False
        self.status_var = tk.StringVar(master=self, value="")
        self._busy_widgets: list[tk.Widget] = []
        self.current_task_id: str | None = None
        self._log_queue: queue.Queue[str] = queue.Queue()
        self._completion_queue: queue.Queue[tuple[TaskSnapshot, Callable | None]] = queue.Queue()
        self._poll_after_id: str | None = None
        self._current_cancellable = True
        self._layout_fit_after_id: str | None = None
        self._content_wraplength = 0
        self._auto_wrapped_labels: set[tk.Widget] = set()

        self.columnconfigure(0, weight=1)
        # Windows 窗口比卡片内容高得多，按内容撑满会在卡片和运行日志之间
        # 留下整片空白；改成内容贴顶、剩余高度归日志。内容本身需要撑满的
        # 页面（表格、清单）传 expand_content=True。
        self._expand_content = expand_content or os.name != "nt"
        content_row, actions_row = (1, 2) if actions_below_content else (2, 1)
        self.rowconfigure(content_row, weight=1)

        header = ttk.Frame(self)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        if title:
            ttk.Label(
                header,
                text=title,
                style="PageTitle.TLabel",
            ).pack(anchor="w")
        tool_id = getattr(self, "tool_id", None)
        if not description and tool_id:
            description = next((item.description for item in default_catalog() if item.tool_id == tool_id), "")
        if description:
            self._description_wraplength = 820
            self.description_label = ttk.Label(
                header,
                text=description,
                style="Muted.TLabel",
                wraplength=820,
            )
            self.description_label.pack(anchor="w", pady=(6, 0))
            header.bind("<Configure>", self._resize_description)

        # Keep creation order aligned with keyboard traversal on both layouts.
        if actions_below_content:
            self.content = ttk.Frame(self)
            self.actions = ttk.Frame(self)
        else:
            self.actions = ttk.Frame(self)
            self.content = ttk.Frame(self)
        self.content.columnconfigure(0, weight=1)
        self.content.grid(row=content_row, column=0, sticky="nsew")
        self.actions.grid(row=actions_row, column=0, sticky="ew",
                          pady=(12, 0) if actions_below_content else (0, 12))

        self.footer = ttk.Frame(self)
        self.footer.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        self.footer.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(self.footer, mode="indeterminate")
        self.progress.bind("<Map>", self._sync_progress_animation)
        self.progress.bind("<Unmap>", self._sync_progress_animation)
        self.progress.grid(row=0, column=0, sticky="ew")
        self.progress.grid_remove()
        self.cancel_button = ttk.Button(
            self.footer, text="取消任务", command=self.cancel_current_task, state="disabled"
        )
        self.cancel_button.grid(row=0, column=1, padx=(8, 0))
        self.cancel_button.grid_remove()
        self.result = ttk.Frame(self.footer)
        self.result.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.result.grid_remove()
        self.result.columnconfigure(0, weight=1)
        self.result_message = ttk.Label(self.result, justify="left", wraplength=400)
        self.result_message.grid(row=0, column=0, sticky="w")
        self.result_single = ttk.Button(self.result, text="打开结果")
        self.result_single.grid(row=0, column=1, sticky="e", padx=(8, 0))
        self.result_single.grid_remove()
        self.result_open = ttk.Menubutton(self.result, text="打开结果")
        self.result_open.grid(row=0, column=1, sticky="e", padx=(8, 0))
        self.result_menu = tk.Menu(self.result_open, tearoff=False)
        self.result_open.configure(menu=self.result_menu)

        self.log_console = LogConsole(self.footer, module=title or "工具箱", compact=True)
        self.log_console.grid(row=3, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        if not self._expand_content:
            self.rowconfigure(content_row, weight=0)
            self.rowconfigure(3, weight=1)
            self.footer.grid_configure(sticky="nsew")
        self._schedule_poll()

    def _resize_description(self, event) -> None:
        # Wrap against the space actually available, not the page's own width:
        # a description wrapped to the page width feeds back into that width and
        # leaves the page exactly one horizontal scrollbar wide.
        viewport = getattr(self.winfo_toplevel(), "page_viewport", None)
        available = viewport.canvas.winfo_width() if viewport is not None else event.width
        wraplength = max(180, min(820, available - 44))
        if wraplength != self._description_wraplength:
            self._description_wraplength = wraplength
            self.description_label.configure(wraplength=wraplength)

    def prepare_for_display(self) -> None:
        self._fit_description()
        self._fit_content_labels()
        self.queue_layout_fit()

    def _fit_description(self) -> None:
        if not hasattr(self, "description_label"):
            return
        viewport = getattr(self.winfo_toplevel(), "page_viewport", None)
        if viewport is None:
            return
        available = viewport.canvas.winfo_width()
        if available <= 1:
            return
        wraplength = max(180, min(820, available - 44))
        if wraplength != self._description_wraplength:
            self._description_wraplength = wraplength
            self.description_label.configure(wraplength=wraplength)

    def _fit_content_labels(self) -> None:
        """Windows 字体比 mac 宽，mac 版未设 wraplength 的长说明会把页面撑出横向滚动条。

        只在页面基类里给 content 区域尚未显式换行的 Label 补一个视口宽度上限，
        页面文件本身保持与 mac 版一致；上限取自视口 canvas，避免「改换行 →
        改宽度 → 再改换行」的反馈循环。已有 wraplength 的标签（日期提示、
        固定说明）一律不动。
        """
        viewport = getattr(self.winfo_toplevel(), "page_viewport", None)
        if viewport is None:
            return
        width = viewport.canvas.winfo_width()
        if width <= 1:
            return
        wraplength = max(240, min(700, width - 100))
        if wraplength == self._content_wraplength:
            return
        self._content_wraplength = wraplength
        self.log_console.status_label.configure(wraplength=max(180, width - 60))
        self.result_message.configure(wraplength=max(180, width - 200))
        for label in list(self._auto_wrapped_labels):
            try:
                label.configure(wraplength=wraplength)
            except tk.TclError:
                self._auto_wrapped_labels.discard(label)
        pending = [self.content]
        while pending:
            widget = pending.pop()
            for child in widget.winfo_children():
                pending.append(child)
                if not isinstance(child, (ttk.Label, tk.Label)) or child in self._auto_wrapped_labels:
                    continue
                try:
                    # ttk.Label 未设换行时 cget 返回空字符串，tk.Label 返回 "0"。
                    if str(child.cget("wraplength")).strip() in ("", "0"):
                        child.configure(wraplength=wraplength)
                        self._auto_wrapped_labels.add(child)
                except tk.TclError:
                    continue

    def queue_layout_fit(self) -> None:
        if self._layout_fit_after_id is None:
            self._layout_fit_after_id = self.after_idle(self._run_layout_fit)

    def _run_layout_fit(self) -> None:
        self._layout_fit_after_id = None
        if self.winfo_ismapped():
            self._fit_description()
            self._fit_content_labels()

    def set_task_console_visible(self, visible: bool) -> None:
        """Show or hide this module's generic task controls and log console."""
        if visible:
            self.footer.grid()
        else:
            self.footer.grid_remove()

    def refresh_viewport(self) -> None:
        """Re-measure the enclosing viewport after adding widgets later.

        延迟装配的页面只改变"请求尺寸"，当前尺寸不变，视口收不到 <Configure>，
        于是一直按旧宽度挤压内容。装配完成后主动让视口重新量一次。
        """
        widget = self.master
        while widget is not None:
            if callable(getattr(widget, "refresh", None)) and hasattr(widget, "canvas"):
                self.after_idle(widget.refresh)
                self.after(80, widget.refresh)
                return
            widget = getattr(widget, "master", None)

    def register_busy_widgets(self, *widgets: tk.Widget) -> None:
        self._busy_widgets.extend(widgets)
        primary = tuple(getattr(self, name, None) for name in (
            "run_button", "export_button", "generate_button", "update_button",
            "upload_button", "predict_button",
        ))
        for widget in widgets:
            if widget in primary and isinstance(widget, ttk.Button):
                widget.configure(style="Primary.TButton")

    def set_busy(self, busy: bool, status: str = "") -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for widget in self._busy_widgets:
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass
        if busy:
            self._schedule_poll()
            self.progress.grid()
            self._sync_progress_animation()
        else:
            self.progress.stop()
            self.progress.grid_remove()
        if status:
            self.status_var.set(status)
            if busy:
                self.log_console.status.set(status)
            elif status == "无数据":
                self.log_console.finish(status)
        if busy:
            self.cancel_button.grid()
        else:
            self.cancel_button.grid_remove()
        self.cancel_button.configure(state="normal" if busy and self._current_cancellable else "disabled")

    def _sync_progress_animation(self, _event=None) -> None:
        # A 10 ms timer can redraw faster than Tk can paint the page, keeping
        # the shared event loop busy. Hidden tasks need no animation at all.
        if self.busy and self.progress.winfo_ismapped():
            self.progress.start(80)
        else:
            self.progress.stop()

    def append_log(self, text: str) -> None:
        line = text.rstrip("\n")
        self._log_queue.put((f"[{datetime.now():%H:%M:%S}] {line}" if line.strip() else line) + "\n")
        if threading.current_thread() is threading.main_thread():
            self._drain_log_queue()

    def _schedule_poll(self) -> None:
        if self._poll_after_id is None:
            self._poll_after_id = self.after(50, self._poll_queues)

    def _has_pending_work(self) -> bool:
        # Cached pages must keep servicing hidden tasks, but an idle page needs
        # no timer. Otherwise visiting more modules adds permanent UI wakeups.
        return (self.busy or self.current_task_id is not None
                or not self._log_queue.empty() or not self._completion_queue.empty())

    def _poll_queues(self) -> None:
        if self._poll_after_id is not None:
            self.after_cancel(self._poll_after_id)
        self._poll_after_id = None
        # Yield to navigation between batches, including logs from hidden pages.
        self._drain_log_queue(limit=200)
        while self._log_queue.empty():
            try:
                snapshot, callback = self._completion_queue.get_nowait()
            except queue.Empty:
                break
            self._finish_snapshot(snapshot, callback)
        if self.current_task_id and self._current_cancellable:
            if self.registry.snapshot(self.current_task_id).state is TaskState.CANCELLING:
                self._show_cancelling()
        if self._has_pending_work():
            self._schedule_poll()

    def _drain_log_queue(self, *, limit: int | None = None, render: bool = True) -> None:
        chunks: list[str] = []
        size = 0
        while limit is None or (len(chunks) < limit and size < 64_000):
            try:
                chunk = self._log_queue.get_nowait()
                chunks.append(chunk)
                size += len(chunk)
            except queue.Empty:
                break
        if not chunks:
            return
        self.log_console.append("".join(chunks), render=render)

    def disclosure(self, parent, row: int, title: str) -> ttk.LabelFrame:
        def toggle():
            if panel.winfo_manager():
                panel.grid_remove()
                button.configure(text=f"▸ {title}")
            else:
                panel.grid()
                button.configure(text=f"▾ {title}")
            self._fit_content_labels()
            self.refresh_viewport()

        button = ttk.Button(parent, text=f"▸ {title}", command=toggle)
        button.grid(row=row, column=0, sticky="w", pady=(8, 0))
        panel = ttk.LabelFrame(parent, text=title, padding=FORM_PADDING)
        panel.grid(row=row + 1, column=0, sticky="ew", pady=(6, 0))
        panel.grid_remove()
        return panel

    def confirm_workbook_overwrite(self, workbooks, date_scope: str, *, backup: bool) -> bool:
        targets = "\n".join(str(path) for path in workbooks)
        backup_text = "写入前生成备份" if backup else "写入前不生成备份"
        return messagebox.askyesno("确认覆盖工作簿",
                                   f"{targets}\n\n{date_scope}\n覆盖非空单元格\n{backup_text}",
                                   icon=messagebox.WARNING, default=messagebox.NO, parent=self)

    def show_results(self, message: str, paths=()) -> None:
        self.result_message.configure(text=message)
        self.result_menu.delete(0, "end")
        files = tuple(dict.fromkeys(Path(path) for path in paths if path))
        completed = getattr(self, "_completed_task_id", None)
        if completed and files:
            self.registry.record_outputs(completed, files)
        for path in files:
            self.result_menu.add_command(label=path.name, command=lambda selected=path: self._open_result_path(selected))
        if len(files) == 1:
            self.result_open.grid_remove()
            self.result_single.configure(command=lambda: self._open_result_path(files[0]))
            self.result_single.grid()
        else:
            self.result_single.grid_remove()
            if files:
                self.result_open.grid()
            else:
                self.result_open.grid_remove()
        self.result.grid()
        self.refresh_viewport()

    def _open_result_path(self, path: Path) -> None:
        try:
            open_path(path)
        except OSError:
            messagebox.showerror("无法打开结果", f"请检查文件或默认打开方式：\n{path}", parent=self)

    def run_output_command(self, command, cwd, token, *, cooperative=False) -> TaskOutput:
        with capture_task_output(utf8_environment()) as (env, result):
            ProcessRunner().run(
                command, cwd=cwd, env=env, token=token, on_output=self.append_log,
                cooperative=cooperative,
            )
            return result()

    def clear_log(self) -> None:
        self.result.grid_remove()
        self._drain_log_queue()
        self.log_console.begin()

    def _task_replay(self, action):
        from .page_contracts import PAGE_BINDINGS
        from .tasks.engine import safe_replay
        from .ui_tasks import page_request

        if getattr(self, "tool_id", None) not in PAGE_BINDINGS:
            return None
        try:
            tool_id, values = page_request(self, action)
            return safe_replay(tool_id, action, values)
        except (AttributeError, ValueError, TypeError, tk.TclError):
            return None

    def _source_task_running(self):
        if self.source_page and any(item.source_page == self.source_page for item in self.registry.active_snapshots()):
            messagebox.showwarning("任务正在运行", "请等待本工具的当前任务完成。", parent=self)
            return True
        return False

    def run_in_thread(
        self,
        worker: Callable[[], T],
        *,
        status: str,
        on_success: Callable[[T], None] | None = None,
        cancellable: bool = True,
        action: str = "run",
    ) -> None:
        if self.busy or self._source_task_running():
            return
        if not self._save_login_draft(action):
            return
        if getattr(self.registry, "remote_business", False) is True and not getattr(worker, "_remote_business", False):
            worker = self.registry.prepare_page_worker(self, status, action=action)
        if not self.log_console._initialized or self.log_console.finished:
            self.log_console.begin(status)
        self._current_cancellable = cancellable
        self.log_console.status.set(status)
        self.set_busy(True, status)

        def task_worker(token, _emit):
            token.raise_if_cancelled()
            if len(inspect.signature(worker).parameters):
                result = run_with_checkpoint(token.raise_if_cancelled, lambda: worker(token))
            else:
                result = run_with_checkpoint(token.raise_if_cancelled, worker)
            token.raise_if_cancelled()
            return result

        self.current_task_id = self.registry.start_callable(
            status,
            task_worker,
            on_done=lambda snapshot: self._completion_queue.put((snapshot, on_success)),
            cancellable=cancellable,
            source_page=self.source_page,
            log_path=self.log_console.path, replay=self._task_replay(action),
        )

    def _finish_success(
        self,
        result: T,
        callback: Callable[[T], None] | None,
    ) -> None:
        self.log_console.finish("已完成")
        self.set_busy(False, "已完成")
        if callback is not None:
            callback(result)

    def _finish_error(self, exc: Exception, details: str) -> None:
        error = classify_error(exc, details)
        self.log_console.append(details, preview=False)
        self.log_console.finish("执行失败", plain_error_summary(error.summary, fallback="任务执行失败"), error.advice)
        self.set_busy(False, "执行失败")
        messagebox.showerror("执行失败", f"{plain_error_summary(error.summary, fallback='任务执行失败')}\n\n{error.advice}", parent=self)

    def cancel_current_task(self) -> None:
        if self.current_task_id and self.registry.cancel(self.current_task_id):
            self._show_cancelling()

    def _show_cancelling(self) -> None:
        self._current_cancellable = False
        self.set_busy(True, "正在取消，等待当前步骤退出…")

    def _finish_snapshot(self, snapshot: TaskSnapshot, callback: Callable | None) -> None:
        self.current_task_id = None
        self._drain_log_queue()
        if snapshot.state is TaskState.SUCCEEDED:
            if isinstance(snapshot.result, TaskOutput):
                warning = bool(snapshot.result.warnings)
            else:
                # Older pages still report notices in their CLI logs.
                output = self.log_console.contents()
                warning = any(marker in output for marker in ("跳过", "回读不一致", "读取失败", "数据缺失", "无数据："))
            state = "完成（有提示）" if warning else "已完成"
            self.log_console.finish(state)
            self.set_busy(False, state)
            if callback is not None:
                self._completed_task_id = snapshot.task_id
                try:
                    callback(snapshot.result)
                finally:
                    self._completed_task_id = None
            return
        if snapshot.state is TaskState.CANCELLED:
            self.log_console.finish("已取消")
            self.set_busy(False, "已取消")
            return
        error = classify_error(snapshot.error or RuntimeError("未知错误"), self.log_console.contents())
        if snapshot.error is not None:
            details = (snapshot.error.log_details if isinstance(snapshot.error, RemoteTaskError)
                       else "".join(traceback.format_exception(snapshot.error)))
            self.log_console.append(details, preview=False)
        self.log_console.finish("执行失败", plain_error_summary(error.summary, fallback="任务执行失败"), error.advice)
        self.set_busy(False, "执行失败")
        kind = getattr(snapshot.error, "kind", None) or getattr(snapshot.error, "error_detail", {}).get("login_kind")
        panel = getattr(self.winfo_toplevel(), "credentials_panel", None)
        if kind == "verification" and panel is not None and callable(getattr(self, "start_login", None)):
            panel.offer_manual_login(self.start_login)
            open_panel = getattr(self.winfo_toplevel(), "show_right_rail", None)
            if open_panel is not None:
                open_panel()
        messagebox.showerror(
            "执行失败", f"{plain_error_summary(error.summary, fallback='任务执行失败')}\n\n{error.advice}", parent=self
        )

    def run_process(
        self,
        command: list[str],
        *,
        cwd: Path,
        status: str,
        on_success: Callable[[int | TaskOutput], None] | None = None,
        cancellable: bool = True,
        action: str = "run",
        structured: bool = False,
    ) -> None:
        if self.busy or self._source_task_running():
            return
        if not self._save_login_draft(action):
            return
        if getattr(self.registry, "remote_business", False) is True:
            worker = self.registry.prepare_page_worker(self, status, command=command, process=True, action=action)
            self.append_log(f"工作目录：{cwd}\n> {shlex.join(command)}")
            self.run_in_thread(worker, status=status, on_success=on_success, cancellable=cancellable, action=action)
            return
        if structured:
            def worker(token):
                return self.run_output_command(
                    command, cwd, token, cooperative=uses_checkpoints(getattr(self, "tool_id", None), action)
                )
            self.append_log(f"工作目录：{cwd}\n> {shlex.join(command)}")
            self.run_in_thread(worker, status=status, on_success=on_success, cancellable=cancellable, action=action)
            return
        if not self.log_console._initialized or self.log_console.finished:
            self.log_console.begin(status)
        self.append_log(f"工作目录：{cwd}\n> {shlex.join(command)}")
        self._current_cancellable = cancellable
        self.log_console.status.set(status)
        self.set_busy(True, status)
        self.current_task_id = self.registry.start_process(
            status,
            command,
            cwd=cwd,
            env=utf8_environment(),
            on_output=self.append_log,
            on_done=lambda snapshot: self._completion_queue.put((snapshot, on_success)),
            cancellable=cancellable,
            cooperative=uses_checkpoints(getattr(self, "tool_id", None), action),
            source_page=self.source_page,
            log_path=self.log_console.path, replay=self._task_replay(action),
        )

    def destroy(self) -> None:
        if self._layout_fit_after_id is not None:
            try:
                self.after_cancel(self._layout_fit_after_id)
            except tk.TclError:
                pass
            self._layout_fit_after_id = None
        # The app has stopped task producers before destroying pages. Persist
        # their queued tail without rebuilding either log view during shutdown.
        while not self._log_queue.empty():
            self._drain_log_queue(limit=200, render=False)
        self.progress.stop()
        if self._poll_after_id is not None:
            try:
                self.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None
        super().destroy()
