from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from .tokens import PAGE_PAD, SP_1, SP_2, TOOLBAR_H, px


class WorkspaceToolbar(ttk.Frame):
    def __init__(self, parent, *, tasks, accounts, diagnostics, update=None, restart=None,
                 status_var: tk.StringVar | None = None):
        super().__init__(parent, padding=(px(parent, PAGE_PAD), px(parent, SP_1)), style="Workspace.TFrame")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, minsize=px(parent, TOOLBAR_H - 2 * SP_1))
        self.breadcrumb_var = status_var if status_var is not None else tk.StringVar(self, "")
        self.breadcrumb_label = ttk.Label(
            self, textvariable=self.breadcrumb_var, style="Breadcrumb.TLabel", anchor="w",
        )
        self.breadcrumb_label.grid(row=0, column=0, sticky="ew")

        self.task_text = tk.StringVar(self, "任务")
        self.task_button = ttk.Button(self, textvariable=self.task_text, command=tasks, style="Quiet.TButton")
        self.task_button.grid(row=0, column=1, padx=(px(parent, SP_2), 0))

        # 账号与诊断收纳于右上角极简菜单，仅在展开时显示；保留按钮属性以兼容既有触发器引用。
        self.accounts_button = ttk.Button(self, command=lambda: accounts(self.more))
        self.diagnostics_button = ttk.Button(self, text="诊断", command=lambda: diagnostics(self.more),
                                             style="Quiet.TButton")
        self.update_button = ttk.Button(self, text="有可用更新", command=update, style="NavUpdate.TButton")
        self.update_retry_button = ttk.Button(self, text="检查更新", style="Quiet.TButton")

        self.more = ttk.Menubutton(self, text="● ⋯", style="Quiet.TMenubutton")
        self.menu = tk.Menu(self.more, tearoff=False)
        self.more.configure(menu=self.menu)
        self.more.grid(row=0, column=2, padx=(px(parent, SP_1), 0))

        self._accounts = accounts
        self._diagnostics = diagnostics
        self._restart = restart
        self._compact = False
        self._update_available = self._update_failed = self._checking = False
        self._highlight = None
        self._attention = 0
        self._running = 0
        self.set_account("neutral")

    def set_compact(self, compact):
        self._compact = bool(compact)

    def set_account(self, kind):
        dot, status, style = {
            "valid": ("●", "已验证", "Verified"),
            "pending": ("○", "验证中", ""),
            "neutral": ("●", "未验证", "Unverified"),
            "error": ("●", "验证失败", "Unverified"),
            "manual": ("●", "需验证", "Unverified"),
        }[kind]
        self.accounts_button.configure(text=f"{dot} 账号", style=f"{style + '.' if style else ''}Quiet.TButton")
        self.more.configure(text=f"{dot} ⋯", style=f"{style + '.' if style else ''}Quiet.TMenubutton")
        self._account_menu_label = f"{dot} 账号 · {status}"
        self._layout()

    def set_task_badge(self, running, attention, *, completed=False):
        self._running = running
        self._attention = attention
        text = f"任务 · 运行中 {running} · 需关注 {attention}" if (running or attention) else "任务"
        if self.task_text.get() != text:
            self.task_text.set(text)
        if completed:
            if self._highlight is not None:
                self.after_cancel(self._highlight)
            self._highlight = self.after(2500, self._end_highlight)
        self._style_badge()

    def _end_highlight(self):
        self._highlight = None
        self._style_badge()

    def _style_badge(self):
        style = ("PulseAttention.Quiet.TButton" if self._highlight else "Attention.Quiet.TButton") if self._attention else (
            "Verified.Quiet.TButton" if self._highlight else "Quiet.TButton")
        if self.task_button.cget("style") != style:
            self.task_button.configure(style=style)

    def set_update(self, *, available=None, failed=None, checking=None, retry=None):
        if available is not None:
            self._update_available = available
        if failed is not None:
            self._update_failed = failed
        if checking is not None:
            self._checking = checking
        if retry is not None:
            self.update_retry_button.configure(command=retry)
        self.update_retry_button.configure(text="检查中…" if self._checking else "检查更新")
        self.update_retry_button.state(["disabled" if self._checking else "!disabled"])

    def _layout(self):
        self.menu.delete(0, "end")
        self.menu.add_command(label=self._account_menu_label, command=lambda: self._accounts(self.more))
        self.menu.add_command(label="环境诊断", command=lambda: self._diagnostics(self.more))
        if self._restart is not None:
            self.menu.add_separator()
            self.menu.add_command(label="重启", command=self._restart)

    def destroy(self):
        if self._highlight is not None:
            self.after_cancel(self._highlight)
        super().destroy()
