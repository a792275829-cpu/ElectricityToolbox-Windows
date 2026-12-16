from __future__ import annotations

import os
import math
import queue
import threading
import inspect
import traceback
import shlex
import time
from datetime import datetime
import tkinter as tk
from pathlib import Path
from tkinter import font, messagebox, ttk
from toolbox_task_output import TaskOutput, capture_task_output
from typing import Callable, TypeVar

from toolbox_log_console import LogConsole, plain_error_summary
from toolbox_platform import open_path, window_scale
from toolbox_cancellation import run_with_checkpoint, uses_checkpoints
from toolbox_redaction import redact

from .catalog import default_catalog
from .page_support import confirm_submission
from .runtime import TaskRegistry, utf8_environment
from .tasks import ProcessRunner, TaskSnapshot, TaskState, classify_error
from .tasks.errors import RemoteTaskError
from .ui.form import FormCard
from .ui.task_center import task_warnings
from .ui.tokens import (
    CANVAS_PAD_X, CARD_PAD, COMPACT_HEIGHT, FORM_LABEL_W, FORM_MAX_W, PAGE_PAD,
    SP_1, SP_2, SP_3, SP_4, fit_text, px, wrap_to_width,
)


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
        fixed_actions: bool = True,
    ) -> None:
        fixed_parent = getattr(parent, "fixed_actions_parent", None) if fixed_actions else None
        pad = (
            (px(parent, CANVAS_PAD_X), px(parent, 20), px(parent, CANVAS_PAD_X), px(parent, SP_4))
            if fixed_parent else px(parent, PAGE_PAD)
        )
        super().__init__(parent, padding=pad, style="Workspace.TFrame" if fixed_parent else "TFrame")
        self._fixed_bar = ttk.Frame(fixed_parent, style="Workspace.TFrame") if fixed_parent else None
        self.ready_summary = tk.StringVar(self, "")
        self.registry = registry
        self.source_page: str | None = None
        self.busy = False
        self.status_var = tk.StringVar(master=self, value="")
        self._busy_widgets: list[tk.Widget] = []
        self._saved_input_states = {}
        self.current_task_id: str | None = None
        self._log_queue: queue.Queue[str] = queue.Queue()
        self._completion_queue: queue.Queue[tuple[TaskSnapshot, Callable | None]] = queue.Queue()
        self._poll_after_id: str | None = None
        self._current_cancellable = True
        self._primary_action = None
        self._layout_fit_after_id: str | None = None
        self._content_wraplength = 0
        self._auto_wrapped_labels: set[tk.Widget] = set()
        self._result_state = "Success"
        self._result_warnings = ()
        self._reveal_task_log = False
        self._has_log_output = False
        self._account_relevant = False
        self._account_kind = "neutral"
        self._open_account_callback = None

        self.columnconfigure(0, weight=1)
        self._expand_content = expand_content or os.name != "nt"
        content_row, actions_row = (1, 2) if actions_below_content else (2, 1)
        self.rowconfigure(content_row, weight=1)

        header = ttk.Frame(self, style="Workspace.TFrame" if self._fixed_bar else "TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, px(self, SP_4)))
        header.columnconfigure(0, weight=1)
        self._header = header
        title_row = ttk.Frame(header, style="Workspace.TFrame" if self._fixed_bar else "TFrame")
        title_row.grid(row=0, column=0, sticky="ew")
        self._sidebar_toggle_button = ttk.Button(title_row, text="☰", style="SidebarToggle.TButton")
        if title:
            ttk.Label(
                title_row,
                text=title,
                style="WorkspaceTitle.TLabel" if self._fixed_bar else "PageTitle.TLabel",
            ).pack(side="left")
        tool_id = getattr(self, "tool_id", None)
        if not description and tool_id:
            description = next((item.description for item in default_catalog() if item.tool_id == tool_id), "")
        self._description = description
        self._description_expanded = False
        if description:
            self.description_label = ttk.Label(
                header,
                text=description,
                style="PageSubtitle.TLabel" if self._fixed_bar else "Muted.TLabel",
                justify="left",
                wraplength=px(self, FORM_LABEL_W),
            )
            self.description_label.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_1), 0))
            self.description_toggle = ttk.Button(header, text="展开说明", style="Quiet.TButton",
                                                  command=self._toggle_description)
            header.bind("<Configure>", lambda event: self._fit_description(event.width))
        if self._fixed_bar is not None and title:
            ttk.Separator(header, orient="horizontal").grid(
                row=2, column=0, sticky="ew", pady=(px(self, SP_3), 0)
            )
        # Keep creation order aligned with keyboard traversal on both layouts.
        if self._fixed_bar is not None:
            self.content = ttk.Frame(self, style="Workspace.TFrame")
            ttk.Separator(self._fixed_bar).grid(row=0, column=0, columnspan=2, sticky="ew")
            self._fixed_bar.columnconfigure(1, weight=1)
            self.actions = ttk.Frame(self._fixed_bar, style="Workspace.TFrame")
        elif actions_below_content:
            self.content = ttk.Frame(self)
            self.actions = ttk.Frame(self, style="ActionStrip.TFrame", padding=(8, 6))
        else:
            self.actions = ttk.Frame(self)
            self.content = ttk.Frame(self)
        self.content.columnconfigure(0, weight=1)
        self.content.grid(row=content_row, column=0, sticky="nsew")
        if self._fixed_bar is not None:
            self.actions.grid(
                row=2, column=0, sticky="w",
                padx=(px(self, CANVAS_PAD_X), px(self, SP_3)),
                pady=px(self, SP_3),
            )
        else:
            self.actions.grid(row=actions_row, column=0, sticky="ew",
                              pady=(12, 0) if actions_below_content else (0, 12))

        self.footer = ttk.Frame(self._fixed_bar or self, style="Workspace.TFrame" if self._fixed_bar else "TFrame")
        if self._fixed_bar is not None:
            self.footer.grid(
                row=2, column=1, sticky="ew",
                padx=(0, px(self, CANVAS_PAD_X)),
                pady=px(self, SP_3),
            )
        else:
            self.footer.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        self.footer.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(self.footer, mode="indeterminate", length=px(self, 96))
        self.progress.bind("<Map>", self._sync_progress_animation)
        self.progress.bind("<Unmap>", self._sync_progress_animation)
        self.progress.grid(row=0, column=0, sticky="e" if self._fixed_bar else "ew")
        self.progress.grid_remove()
        self.cancel_button = ttk.Button(
            self.actions if self._fixed_bar else self.footer,
            text="取消任务", command=self.cancel_current_task, state="disabled", style="Danger.TButton",
        )
        if self._fixed_bar is None:
            self.cancel_button.grid(row=0, column=3, padx=(px(self, SP_2), 0))
            self.cancel_button.grid_remove()
        self.result = ttk.Frame(self._fixed_bar or self.footer)
        if self._fixed_bar is not None:
            self.result.grid(row=1, column=0, columnspan=2, sticky="ew",
                             padx=px(self, CANVAS_PAD_X), pady=(px(self, SP_2), 0))
        else:
            self.result.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(px(self, SP_1), 0))
        self.result.grid_remove()
        self.result.columnconfigure(0, weight=1)
        self._result_text = ""
        self._output_directory = None
        self._manual_log = False
        self._task_action = "run"
        self._retry_label = None
        self._retry_traces = []
        self.result_message = ttk.Label(self.result, justify="left")
        self.result_message.grid(row=0, column=0, sticky="ew")
        self.result_message.bind("<Configure>", self._fit_result_text)
        self.result_single = ttk.Button(self.result, text="打开结果", style="Quiet.TButton")
        self.result_open = ttk.Menubutton(self.result, text="打开结果")
        self.result_menu = tk.Menu(self.result_open, tearoff=False)
        self.result_open.configure(menu=self.result_menu)
        self.result_single.grid(row=0, column=1, sticky="e")
        self.result_open.grid(row=0, column=2, sticky="e")
        self.result_dismiss = ttk.Button(self.result, text="×", style="Dismiss.Quiet.TButton",
                                         command=self._dismiss_result)
        self.result_dismiss.grid(row=0, column=3, sticky="e")

        self.log_console = LogConsole(self if self._fixed_bar else self.footer,
                                      module=title or "工具箱", compact=True)
        if self._fixed_bar is not None:
            self.log_console.grid(row=5, column=0, sticky="ew", pady=(8, 0))
            self.log_console.add_inline_view()
            self.log_console.grid_remove()
            self._log_scroll_position = 0.0
            self._summary_text = tk.StringVar(self)
            self._summary_label = ttk.Label(self.footer, textvariable=self._summary_text,
                                            style="FormSubtle.TLabel", anchor="e")
            self._summary_label.grid(row=0, column=1, sticky="ew", padx=(px(self, SP_2), 0))
            self.footer.columnconfigure(0, weight=0)
            self.footer.columnconfigure(1, weight=1)
            self._summary_label.bind("<Configure>", self._sync_fixed_summary)
            self._auth_pill = ttk.Button(
                self.footer,
                text="● 清能账号未登录 · 去登录 →",
                style="AuthHint.TButton",
                command=self._open_account_panel,
            )
            self._auth_pill.grid(row=0, column=2, sticky="e", padx=(px(self, SP_2), 0))
            self._auth_pill.grid_remove()
            self._log_toggle = ttk.Button(self.footer, text="日志 ▸", command=self.toggle_log, style="GhostAction.TButton")
            self._log_toggle.grid(row=0, column=3, sticky="e", padx=(px(self, SP_1), 0))
            self._log_toggle.grid_remove()
            self._feedback = ttk.Label(self, textvariable=self.log_console.summary, justify="left",
                                       style="WorkspaceError.TLabel")
            self._feedback.grid(row=4, column=0, sticky="ew", pady=(8, 0))
            wrap_to_width(self._feedback, header)
            self._feedback.grid_remove()
            self.status_var.trace_add("write", self._sync_fixed_summary)
            self.ready_summary.trace_add("write", self._sync_fixed_summary)
            self.log_console.summary.trace_add("write", self._sync_fixed_summary)
            self._sync_fixed_summary()
            self._fixed_bar.bind("<Configure>", self._fit_fixed_actions)
        else:
            self.log_console.grid(row=3, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        if not self._expand_content:
            self.rowconfigure(content_row, weight=0)
            if self._fixed_bar is None:
                self.rowconfigure(3, weight=1)
                self.footer.grid_configure(sticky="nsew")
        self._schedule_poll()

    def set_sidebar_toggle(self, collapsed: bool, command: Callable[[], None]) -> None:
        self._sidebar_toggle_button.configure(command=command)
        if collapsed:
            if not self._sidebar_toggle_button.winfo_manager():
                children = self._sidebar_toggle_button.master.pack_slaves()
                if children:
                    self._sidebar_toggle_button.pack(side="left", padx=(0, px(self, SP_2)), before=children[0])
                else:
                    self._sidebar_toggle_button.pack(side="left", padx=(0, px(self, SP_2)))
        elif self._sidebar_toggle_button.winfo_manager():
            self._sidebar_toggle_button.pack_forget()

    def sync_account_context(self, *, relevant: bool, kind: str, open_account=None) -> None:
        self._account_relevant = relevant
        self._account_kind = kind
        self._open_account_callback = open_account
        if self._fixed_bar is None:
            return
        needs_login = relevant and kind in {"error", "manual", "neutral"} and not self.busy
        if needs_login:
            label = "● 清能账号异常 · 去核对 →" if kind == "error" else "● 清能账号未登录 · 去登录 →"
            self._auth_pill.configure(text=label)
            self._auth_pill.grid()
        else:
            self._auth_pill.grid_remove()

    def _open_account_panel(self) -> None:
        if self._open_account_callback is not None:
            self._open_account_callback()
        else:
            show = getattr(self.winfo_toplevel(), "show_credentials", None)
            if callable(show):
                show()

    def invoke_primary(self) -> bool:
        button = self._primary_action
        if button is None or self.busy:
            return False
        if not button.winfo_viewable() or button.instate(("disabled",)):
            return False
        button.invoke()
        return True

    def map_fixed_actions(self, visible: bool) -> None:
        if self._fixed_bar is None:
            return
        if visible:
            self._fixed_bar.grid(row=1, column=0, sticky="ew")
        else:
            self._fixed_bar.grid_remove()

    def _sync_fixed_summary(self, *_args) -> None:
        raw_ready = self.ready_summary.get()
        if raw_ready == "就绪":
            raw_ready = ""
        status = self.status_var.get() or raw_ready
        if not self.busy and self.result.winfo_manager():
            status = ""
        if self.busy:
            status += f" · {int(time.monotonic() - self.log_console.started)} 秒"
            if self.progress.cget("mode") == "determinate":
                status += f" · {round(float(self.progress.cget('value')))}%"
            if not self._current_cancellable and not status.startswith("正在取消"):
                status = f"写入保护中（不可取消） · {status}"
        width = self._summary_label.winfo_width()
        if width > 1 and status:
            status = fit_text(self._summary_label, status, width)
        if status != self._summary_text.get():
            self._summary_text.set(status)
        if self.busy or self._has_log_output or self.log_console.contents():
            if not self._log_toggle.winfo_manager():
                self._log_toggle.grid()
        elif self._log_toggle.winfo_manager() and not self.log_console.winfo_manager():
            self._log_toggle.grid_remove()
        if self.log_console.summary.get() and not self.result.winfo_manager() and not self.log_console.winfo_manager():
            self._feedback.grid()
        else:
            self._feedback.grid_remove()

    def _fit_fixed_actions(self, _event=None) -> None:
        width = self._fixed_bar.winfo_width()
        if width < 2:
            return
        scale = window_scale(self)
        actions_w = self.actions.winfo_reqwidth()
        wide = width >= max(round(520 * scale), actions_w + round((280 if self.busy else 140) * scale))
        pad_x = px(self, CANVAS_PAD_X)
        if wide:
            self.actions.grid_configure(row=2, column=0, columnspan=1, sticky="w",
                                        padx=(pad_x, px(self, SP_3)), pady=px(self, SP_3))
            self.footer.grid_configure(row=2, column=1, columnspan=1, sticky="ew",
                                       padx=(0, pad_x), pady=px(self, SP_3))
        else:
            self.actions.grid_configure(row=2, column=0, columnspan=2, sticky="w",
                                        padx=pad_x, pady=(px(self, SP_2), px(self, SP_1)))
            self.footer.grid_configure(row=3, column=0, columnspan=2, sticky="ew",
                                       padx=pad_x, pady=(0, px(self, SP_2)))

    def toggle_log(self) -> None:
        self._manual_log = True
        if not self.log_console.winfo_manager():
            self._show_inline_log()
            return
        self._hide_inline_log()

    def _hide_inline_log(self) -> None:
        viewport = self.winfo_toplevel().page_viewport
        if self.log_console.winfo_manager():
            self.log_console.grid_remove()
            self._log_toggle.configure(text="日志 ▸")
            self.update_idletasks()
            viewport.refresh()
            if self.winfo_viewable():
                viewport.canvas.yview_moveto(self._log_scroll_position)
        self._reveal_task_log = False

    def _show_inline_log(self, *, first_issue=False) -> None:
        viewport = self.winfo_toplevel().page_viewport
        if not self.log_console.winfo_manager():
            self._log_scroll_position = viewport.canvas.yview()[0]
            self.log_console.grid()
            self._log_toggle.configure(text="日志 ▾")
        self.log_console.refresh_inline_view(first_issue=first_issue)
        if self.winfo_viewable():
            self.update_idletasks()
            viewport.refresh()
            viewport.reveal(self.log_console.header)
            self._reveal_task_log = False
        else:
            self._reveal_task_log = first_issue

    def _finish_inline_log(self, *, issue=False):
        if self._fixed_bar is None:
            return
        if issue and (not self._manual_log or self.log_console.winfo_manager()):
            self._show_inline_log(first_issue=True)
        elif not issue and not self._manual_log:
            self._hide_inline_log()

    def prepare_for_display(self) -> None:
        if self._fixed_bar is not None and not getattr(self, "_workspace_style_applied", False):
            self._workspace_style_applied = True
            for section in self.content.winfo_children():
                if isinstance(section, ttk.LabelFrame) and not section.cget("style"):
                    section.configure(style="Workspace.TLabelframe")
                    for label in section.winfo_children():
                        if isinstance(label, ttk.Label) and not label.cget("style"):
                            label.configure(style="Panel.TLabel")
            pending = [self.content]
            while pending:
                widget = pending.pop()
                pending.extend(widget.winfo_children())
                if isinstance(widget, (ttk.Entry, ttk.Checkbutton, ttk.Radiobutton)) and widget not in self._busy_widgets:
                    self._busy_widgets.append(widget)
        self._fit_description()
        self._fit_content_labels()
        self.queue_layout_fit()
        if self._reveal_task_log:
            self.after_idle(lambda: self._finish_inline_log(issue=True) if self._reveal_task_log else None)

    def _toggle_description(self):
        self._description_expanded = not self._description_expanded
        self._fit_description()
        self.refresh_viewport()

    def _fit_description(self, header_width=None) -> None:
        if not hasattr(self, "description_label"):
            return
        viewport = getattr(self.winfo_toplevel(), "page_viewport", None)
        top = self.winfo_toplevel()
        available = (viewport.canvas.winfo_width() - 2 * px(self, PAGE_PAD) if viewport is not None
                     else header_width or self.description_label.master.winfo_width())
        if available <= 1:
            return
        text = self._description
        style = ttk.Style(self)
        face = getattr(self, "_description_font", None)
        if face is None:
            choice = style.lookup(self.description_label.cget("style"), "font") or "TkDefaultFont"
            face = self._description_font = font.Font(root=self, font=choice)
        compact = top.winfo_height() < px(self, COMPACT_HEIGHT) and face.measure(text) > available
        collapsed = compact and not self._description_expanded
        layout = available, compact, collapsed
        if layout == getattr(self, "_description_layout", None):
            return
        self._description_layout = layout
        if collapsed:
            self.description_toggle.configure(text="展开说明")
            line_width = max(0, available - self.description_toggle.winfo_reqwidth() - px(self, SP_2))
            while text and face.measure(text + "…") > line_width:
                text = text[:-1]
            text += "…"
        if compact:
            self.description_toggle.configure(text="展开说明" if collapsed else "收起说明")
            self.description_toggle.grid(row=1, column=1, sticky="ne")
        else:
            self.description_toggle.grid_remove()
        span = 1 if compact else 2
        self.description_label.grid_configure(columnspan=span)
        self.description_label.configure(text=text, wraplength=0 if collapsed else max(1, available -
            (self.description_toggle.winfo_reqwidth() + px(self, SP_2) if compact else 0)))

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
        if self._fixed_bar is not None and not self._expand_content:
            usable = max(1, width - 2 * px(self, CANVAS_PAD_X))
            extra_right = max(0, usable - px(self, FORM_MAX_W))
            self.content.grid_configure(padx=(0, extra_right))
            wraplength = max(1, min(usable, px(self, FORM_MAX_W)) - px(self, SP_4))
        else:
            wraplength = max(1, width - px(self, 2 * (PAGE_PAD + CARD_PAD + SP_2)))
        if wraplength == self._content_wraplength:
            return
        self._content_wraplength = wraplength
        if self._fixed_bar is not None:
            self._fit_fixed_actions()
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

    def place_page_actions(self, primary: ttk.Button, *secondary: ttk.Button) -> None:
        """Use the same reading order and one emphasized action on tool pages."""
        self._primary_action = primary
        for index, button in enumerate((*secondary, primary)):
            if button is primary:
                primary_style = "WorkspacePrimary.TButton" if self._fixed_bar else "Primary.TButton"
                button.configure(style=primary_style)
                if self._fixed_bar is not None:
                    text = button.cget("text")
                    if text and not text.startswith("▷"):
                        button.configure(text=f"▷ {text}  Ctrl+↵")
            else:
                button.configure(style="GhostAction.TButton" if self._fixed_bar else "TButton")
            button.pack(side="left", padx=(px(self, SP_2) if index else 0, 0))

    def register_busy_widgets(self, *widgets: tk.Widget) -> None:
        self._busy_widgets.extend(widgets)
        primary = tuple(getattr(self, name, None) for name in (
            "run_button", "export_button", "generate_button", "update_button",
            "upload_button", "predict_button",
        ))
        for widget in widgets:
            if widget in primary and isinstance(widget, ttk.Button):
                widget.configure(style="WorkspacePrimary.TButton" if self._fixed_bar else "Primary.TButton")

    def set_busy(self, busy: bool, status: str = "") -> None:
        was_busy = self.busy
        if busy and not self.busy:
            self._reset_retry_label()
            self._manual_log = False
            # Older files remain in task history, not in the next run's result area.
            self.result.grid_remove()
            self._result_state = "Success"
            self._result_warnings = ()
            self.progress.configure(mode="indeterminate", value=0)
        self.busy = busy
        for widget in self._busy_widgets:
            try:
                if busy and not was_busy:
                    self._saved_input_states[widget] = widget.cget("state")
                if busy:
                    widget.configure(state="disabled")
                elif widget in self._saved_input_states:
                    widget.configure(state=self._saved_input_states[widget])
            except tk.TclError:
                try:
                    if busy and not was_busy:
                        self._saved_input_states[widget] = bool(widget.instate(("disabled",)))
                    if busy:
                        widget.state(["disabled"])
                    elif widget in self._saved_input_states:
                        was_disabled = bool(self._saved_input_states[widget])
                        widget.state(["disabled" if was_disabled else "!disabled"])
                except tk.TclError:
                    pass
        if not busy:
            self._saved_input_states.clear()
        if busy:
            self._has_log_output = True
            self._schedule_poll()
            self.progress.grid()
            self._sync_progress_animation()
        else:
            self.progress.stop()
            self.progress.grid_remove()
        if self._fixed_bar is not None:
            self.sync_account_context(
                relevant=self._account_relevant,
                kind=self._account_kind,
                open_account=self._open_account_callback,
            )
        if status:
            self.status_var.set(status)
            if busy:
                self.log_console.status.set(status)
            elif status == "无数据":
                self.log_console.finish(status)
        self._sync_cancel_control()
        if busy and not was_busy and self._fixed_bar is not None:
            self._show_inline_log()

    def _sync_cancel_control(self):
        cancellable = self.busy and self._current_cancellable
        self.cancel_button.configure(state="normal" if cancellable else "disabled")
        if self._fixed_bar is not None:
            if cancellable:
                if self._primary_action is not None:
                    self._primary_action.pack_forget()
                self.cancel_button.pack(side="left", padx=(px(self, SP_2), 0))
            else:
                self.cancel_button.pack_forget()
                if self._primary_action is not None and not self._primary_action.winfo_manager():
                    self._primary_action.pack(side="left", padx=(px(self, SP_2), 0))
            self._fit_fixed_actions()
            self._sync_fixed_summary()
        elif self.busy:
            self.cancel_button.grid()
        else:
            self.cancel_button.grid_remove()

    def _sync_progress_animation(self, _event=None) -> None:
        # A 10 ms timer can redraw faster than Tk can paint the page, keeping
        # the shared event loop busy. Hidden tasks need no animation at all.
        if self.busy and self.progress.winfo_ismapped() and str(self.progress.cget("mode")) == "indeterminate":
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
        if self.current_task_id:
            snapshot = self.registry.snapshot(self.current_task_id)
            if self._current_cancellable and snapshot.state is TaskState.CANCELLING:
                self._show_cancelling()
            elif snapshot.state is TaskState.RUNNING:
                if self._current_cancellable != snapshot.cancellable:
                    self._current_cancellable = snapshot.cancellable
                    self._sync_cancel_control()
                if snapshot.progress is not None and math.isfinite(snapshot.progress):
                    if str(self.progress.cget("mode")) != "determinate":
                        self.progress.stop()
                        self.progress.configure(mode="determinate")
                    self.progress.configure(value=100 * max(0, min(snapshot.progress, 1)))
                if snapshot.message:
                    step = redact(snapshot.message.splitlines()[0]) if snapshot.message.strip() else ""
                    if step and step != self.status_var.get():
                        self.status_var.set(step)
        if self._fixed_bar is not None and self.busy and self.winfo_ismapped():
            self._sync_fixed_summary()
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
        self._has_log_output = True
        self.log_console.append("".join(chunks), render=render)
        if self._fixed_bar is not None and not self._log_toggle.winfo_manager():
            self._log_toggle.grid()

    def disclosure(self, parent, row: int, title: str, *, columnspan=1) -> FormCard:
        def toggle():
            if panel.winfo_manager():
                panel.grid_remove()
                button.configure(text=f"{title} ▾")
            else:
                panel.grid()
                button.configure(text=f"{title} ▴")
            self._fit_content_labels()
            self.refresh_viewport()

        button = ttk.Button(parent, text=f"{title} ▾", command=toggle, style="SummaryLink.TButton")
        button.grid(row=row, column=0, columnspan=columnspan, sticky="w", pady=(px(self, SP_2), 0))
        panel = FormCard(parent, text=title)
        panel.grid(row=row + 1, column=0, columnspan=columnspan, sticky="ew", pady=(px(self, SP_1), 0))
        panel.grid_remove()
        return panel

    def confirm_workbook_overwrite(self, workbooks, date_scope: str, *, backup: bool) -> bool:
        return self.confirm_workbook_write(workbooks, date_scope, overwrite=True, backup=backup)

    def confirm_workbook_write(self, workbooks, date_scope: str, *, overwrite: bool, backup: bool) -> bool:
        return self.confirm_submission(
            "即将修改原工作簿", "确认更新原表",
            ("请关闭占用目标文件的 Excel 或 WPS 窗口。",), workbooks,
            risk_level="warning" if overwrite else "info",
            summary_rows=(
                ("日期范围", date_scope),
                ("写入策略", "覆盖非空单元格" if overwrite else "保留非空单元格，仅填空白"),
                ("备份保护", "写入前生成时间戳备份" if backup else "未启用"),
            ),
        )

    def confirm_submission(self, title: str, submit_text: str, details, targets=(), **review) -> bool:
        return confirm_submission(self, title, submit_text, details, targets, **review)

    def show_results(self, message: str, paths=(), *, primary=None, labels=None) -> None:
        files = self._show_result_files(paths, primary=primary, labels=labels)
        count = f" · 输出 {len(files)} 个文件" if files and getattr(self, "_completed_task_id", None) else ""
        warnings = f" · {len(self._result_warnings)} 条提示" if self._result_warnings else ""
        if count or warnings:
            message = message.rstrip("。")
        self._result_text = redact(f"{message}{count}{warnings}")
        self.result.configure(style=f"{self._result_state}.Result.TFrame")
        self.result_message.configure(style=f"{self._result_state}.Result.TLabel")
        self.result.grid()
        self._sync_result_actions()
        self._fit_result_text()
        if self._fixed_bar is not None:
            self._sync_fixed_summary()
            self._fit_fixed_actions()
        self.refresh_viewport()

    def _fit_result_text(self, _event=None):
        width = self.result_message.winfo_width()
        text = self._result_text
        if width > 1:
            text = fit_text(self.result_message, text, max(0, width - px(self, SP_4)))
        else:
            text = " ".join(text.split())
        if text != self.result_message.cget("text"):
            self.result_message.configure(text=text)

    def _dismiss_result(self):
        self.result.grid_remove()
        self.status_var.set("")
        self.refresh_viewport()

    def add_result_note(self, message, paths=()):
        self._result_text = redact(f"{self._result_text} · {message}")
        if paths:
            self._show_result_files(paths)
            self._sync_result_actions()
        self._fit_result_text()
        self.refresh_viewport()

    def _show_result_files(self, paths, *, primary=None, labels=None):
        files = self._result_files = tuple(dict.fromkeys(Path(path) for path in paths if path))
        completed = getattr(self, "_completed_task_id", None)
        if completed and files:
            self.registry.record_outputs(completed, files)
        self._result_labels = labels or {}
        self._result_primary = files[0] if len(files) == 1 else primary if primary in files else None
        return files

    def _sync_result_actions(self):
        from .ui.path_chip import PathChip

        menu = self.result_menu
        menu.delete(0, "end")
        primary = self._result_primary
        self.result_single.grid_remove()
        self.result_open.grid_remove()
        if primary:
            self.result_single.configure(text=self._result_labels.get(primary, "打开结果"),
                                         command=lambda: self._open_result_path(primary))
            self.result_single.grid()
        for path in self._result_files:
            if path != primary:
                menu.add_command(label=self._result_labels.get(path, redact(path.name)),
                                 command=lambda selected=path: self._open_result_path(selected))

        # Keep shortcuts to distinct destinations, e.g. a dated report subfolder.
        known = {widget.folder_path() for widget in self._busy_widgets
                 if isinstance(widget, PathChip) and widget.opens_folder}
        if self._output_directory:
            known.add(self._output_directory())
        known.update(self._result_files)
        folders = dict.fromkeys(p.parent for p in self._result_files if p.parent not in known and not p.is_dir())
        if folders and menu.index("end") is not None:
            menu.add_separator()
        for folder in folders:
            label = "打开所在文件夹" if len(folders) == 1 else redact(f"文件夹 · {folder}")
            menu.add_command(label=label, command=lambda selected=folder: self._open_result_path(selected))
        if menu.index("end") is not None:
            self.result_open.configure(text="" if primary else "打开结果", width=0 if primary else 8)
            self.result_open.grid()

    def _reset_retry_label(self, *_):
        for variable, token in self._retry_traces:
            variable.trace_remove("write", token)
        self._retry_traces.clear()
        if self._retry_label:
            button, original, replacement = self._retry_label
            if button.cget("text") == replacement:
                button.configure(text=original)
            self._retry_label = None

    def _mark_retry(self):
        from .page_contracts import PAGE_BINDINGS

        button = {"run": self._primary_action, "predict": self._primary_action,
                  "update": getattr(self, "update_button", None),
                  "preview": getattr(self, "preview_button", None)}.get(self._task_action)
        if button is None:
            return
        self._reset_retry_label()
        original = button.cget("text")
        action = original.removeprefix("▷ ").removesuffix("  Ctrl+↵")
        if not action:
            return
        retry = "重新" + action.removeprefix("开始").removeprefix("运行")
        replacement = original.replace(action, retry, 1)
        button.configure(text=replacement)
        self._retry_label = (button, original, replacement)
        binding = PAGE_BINDINGS.get(getattr(self, "tool_id", None))
        fields = binding.fields if binding else ()
        variables = [getattr(self, name, None) for name in (*fields, "selection_var", "monthly", "monthly_type")]
        variables.extend(getattr(self, "_station_choices", {}).values())
        variables.extend(getattr(self, "_station_paths", ()))
        for variable in variables:
            if isinstance(variable, tk.Variable):
                self._retry_traces.append((variable, variable.trace_add("write", self._reset_retry_label)))

    def _show_failure_result(self, status, summary):
        pending = status == "待核实"
        self._result_state = "Warning" if pending else "Error"
        self.show_results(f"{status} · {summary}")
        if not pending:
            self._mark_retry()
        self._finish_inline_log(issue=True)

    def _open_result_path(self, path: Path) -> None:
        try:
            open_path(path)
        except OSError:
            if path.parent.is_dir() and messagebox.askyesno(
                "无法打开结果", f"无法打开 {path.name}。打开所在目录？", default=messagebox.NO, parent=self,
            ):
                try:
                    open_path(path.parent)
                except OSError:
                    messagebox.showerror("无法打开目录", "请检查目录访问权限。", parent=self)
            else:
                messagebox.showinfo("结果位置", str(path), parent=self)

    def run_output_command(self, command, cwd, token, *, cooperative=False) -> TaskOutput:
        with capture_task_output(utf8_environment()) as (env, result):
            ProcessRunner().run(
                command, cwd=cwd, env=env, token=token, on_output=self.append_log,
                cooperative=cooperative,
            )
            return result()

    def clear_log(self) -> None:
        self.result.grid_remove()
        self._result_state = "Success"
        self._result_warnings = ()
        self._drain_log_queue()
        self.log_console.begin()

    def _task_replay(self, action, request=None):
        from .page_contracts import PAGE_BINDINGS
        from .tasks.engine import safe_replay
        from .ui_tasks import page_request

        if getattr(self, "tool_id", None) not in PAGE_BINDINGS:
            return None
        try:
            tool_id, values = request if request is not None else page_request(self, action)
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
        request=None,
    ) -> None:
        if self.busy or self._source_task_running():
            return
        if not self._save_login_draft(action):
            return
        if getattr(self.registry, "remote_business", False) is True and not getattr(worker, "_remote_business", False):
            kwargs = {"request": request} if request is not None else {}
            worker = self.registry.prepare_page_worker(self, status, action=action, **kwargs)
        if not self.log_console._initialized or self.log_console.finished:
            self.log_console.begin(status)
        self._task_action = action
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
            log_path=self.log_console.path, replay=self._task_replay(action, request),
        )

    def _finish_success(
        self,
        result: T,
        callback: Callable[[T], None] | None,
    ) -> None:
        self.log_console.finish("已完成")
        self.set_busy(False, "已完成")
        self._finish_inline_log()
        self.show_results("已完成")
        if callback is not None:
            callback(result)

    def _finish_error(self, exc: Exception, details: str) -> None:
        error = classify_error(exc, details)
        self.log_console.append(details, preview=False)
        self.log_console.finish("执行失败", plain_error_summary(error.summary, fallback="任务执行失败"), error.advice)
        self.set_busy(False, "执行失败")
        summary = plain_error_summary(error.summary, fallback="任务执行失败")
        self._show_failure_result("执行失败", summary)
        if self._fixed_bar is None:
            messagebox.showerror("执行失败", redact(f"{summary}\n\n{error.advice}"), parent=self)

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
            warnings = task_warnings(snapshot)
            self._result_warnings = warnings
            self._result_state = "Warning" if warnings else "Success"
            state = "完成（有提示）" if warnings else "已完成"
            if warnings:
                self.log_console.append("警告\n" + "\n".join(warnings), preview=False)
            self.log_console.finish(state)
            self.set_busy(False, state)
            self._finish_inline_log(issue=bool(warnings))
            self._completed_task_id = snapshot.task_id
            try:
                if callback is not None:
                    callback(snapshot.result)
                if not self.result.winfo_manager():
                    self.show_results(state, snapshot.outputs)
            finally:
                self._completed_task_id = None
            return
        if snapshot.state is TaskState.CANCELLED:
            self.log_console.finish("已取消")
            self.set_busy(False, "已取消")
            self._finish_inline_log()
            self._result_state = "Info"
            self.show_results("已取消")
            return
        error = classify_error(snapshot.error or RuntimeError("未知错误"), self.log_console.contents())
        if snapshot.error is not None:
            details = (snapshot.error.log_details if isinstance(snapshot.error, RemoteTaskError)
                       else "".join(traceback.format_exception(snapshot.error)))
            self.log_console.append(details, preview=False)
        status = "待核实" if snapshot.pending_verification else "执行失败"
        advice = ("请先核对目标系统中已提交的记录，再决定是否重新操作。"
                  if snapshot.pending_verification else error.advice)
        summary = plain_error_summary(error.summary, fallback="任务执行失败")
        self.log_console.finish(status, summary, advice)
        self.set_busy(False, status)
        self._show_failure_result(status, summary)
        kind = getattr(snapshot.error, "kind", None) or getattr(snapshot.error, "error_detail", {}).get("login_kind")
        panel = getattr(self.winfo_toplevel(), "credentials_panel", None)
        open_panel = getattr(self.winfo_toplevel(), "show_credentials", None)
        if kind in {"verification", "credentials"} and panel is not None and open_panel is not None:
            if kind == "verification":
                panel.offer_manual_login(self.start_login)
            self.sync_account_context(relevant=True, kind="error", open_account=open_panel)
        elif self._fixed_bar is None and (self.winfo_ismapped() or not self.winfo_toplevel().winfo_ismapped()):
            messagebox.showerror(status, f"{summary}\n\n{advice}", parent=self)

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
        request=None,
    ) -> None:
        if self.busy or self._source_task_running():
            return
        if not self._save_login_draft(action):
            return
        if getattr(self.registry, "remote_business", False) is True:
            kwargs = {"request": request} if request is not None else {}
            worker = self.registry.prepare_page_worker(self, status, command=command, process=True, action=action, **kwargs)
            self.append_log(f"工作目录：{cwd}\n> {shlex.join(command)}")
            self.run_in_thread(worker, status=status, on_success=on_success, cancellable=cancellable, action=action,
                               request=request)
            return
        if structured:
            def worker(token):
                return self.run_output_command(
                    command, cwd, token, cooperative=uses_checkpoints(getattr(self, "tool_id", None), action)
                )
            self.append_log(f"工作目录：{cwd}\n> {shlex.join(command)}")
            self.run_in_thread(worker, status=status, on_success=on_success, cancellable=cancellable, action=action,
                               request=request)
            return
        if not self.log_console._initialized or self.log_console.finished:
            self.log_console.begin(status)
        self.append_log(f"工作目录：{cwd}\n> {shlex.join(command)}")
        self._task_action = action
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
            log_path=self.log_console.path, replay=self._task_replay(action, request),
        )

    def destroy(self) -> None:
        self._reset_retry_label()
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
        if self._fixed_bar is not None:
            self._fixed_bar.destroy()
        super().destroy()
