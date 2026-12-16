from __future__ import annotations

import logging
import tkinter as tk
from functools import partial
from tkinter import filedialog, messagebox, ttk

from toolbox_background_read import BackgroundRead
from toolbox_platform import windows_high_contrast
from toolbox_ui_palette import ERROR, WARNING

from ..diagnostics import (
    DiagnosticCheck,
    DiagnosticLevel,
    DiagnosticReport,
    cached_environment_checks,
    diagnose_path,
)
from ..runtime import ToolPaths


_STATUS_ICON = {
    DiagnosticLevel.OK: "✓",
    DiagnosticLevel.WARNING: "⚠",
    DiagnosticLevel.ERROR: "✗",
}


class DiagnosticCenterPanel(ttk.Frame):
    """常驻右侧的只读运行诊断摘要，不介入任何业务脚本。"""

    def __init__(self, parent: tk.Misc, paths: ToolPaths, *, show_title: bool = True) -> None:
        super().__init__(parent, padding=(12, 10), style="Panel.TFrame")
        self.paths = paths
        self.report: DiagnosticReport | None = None
        self._summary_text = ""
        self._copy_feedback_id = None
        self._visible_checks: list[DiagnosticCheck] = []

        header = ttk.Frame(self, style="Panel.TFrame")
        header.pack(fill="x")
        if show_title:
            ttk.Label(header, text="运行诊断", style="PanelTitle.TLabel").pack(side="left")
        self.refresh_button = ttk.Button(header, text="重新检查", command=self.refresh, style="GhostAction.TButton")
        self.refresh_button.pack(side="right" if show_title else "left")
        self._environment_read = BackgroundRead(self)
        self._file_read = BackgroundRead(self)
        self._high_contrast = windows_high_contrast()

        self.health_var = tk.StringVar(self, "正在检查…")
        self.summary_var = tk.StringVar(self, "")
        self.health_label = ttk.Label(self, textvariable=self.health_var, style="DiagnosticStatus.TLabel")
        self.health_label.pack(anchor="w", pady=(8, 2))
        ttk.Label(self, textvariable=self.summary_var, style="Muted.TLabel").pack(anchor="w")

        self.checks_frame = ttk.Frame(self)
        self.checks_frame.columnconfigure(0, weight=1)
        self.check_list = tk.Listbox(
            self.checks_frame,
            width=30,
            height=3,
            borderwidth=0,
            activestyle="none",
            exportselection=False,
        )
        self.check_list.grid(row=0, column=0, sticky="ew")
        self.check_scrollbar = ttk.Scrollbar(self.checks_frame, orient="vertical", command=self.check_list.yview)
        self.check_scrollbar.grid(row=0, column=1, sticky="ns")
        self.check_list.configure(yscrollcommand=self.check_scrollbar.set)
        self.check_list.bind("<<ListboxSelect>>", self._show_selected)

        self.detail_var = tk.StringVar(self, "")
        self.detail_label = ttk.Label(
            self,
            textvariable=self.detail_var,
            style="Muted.TLabel",
            wraplength=250,
            justify="left",
        )

        self.bind("<Configure>", lambda event: self.detail_label.configure(
            wraplength=max(1, event.width - 24)), add="+")
        actions = ttk.Frame(self)
        self.actions = actions
        actions.pack(fill="x", pady=(8, 0))
        actions.columnconfigure(0, weight=1)
        actions.columnconfigure(1, weight=1)
        self.file_button = ttk.Button(actions, text="检查文件…", command=self._check_file)
        self.file_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        ttk.Button(actions, text="复制报告", command=self._copy_report).grid(
            row=0, column=1, sticky="ew", padx=(4, 0)
        )

        self._start_refresh(force=False)

    def refresh(self) -> None:
        self._start_refresh(force=True)

    def _start_refresh(self, *, force: bool) -> None:
        if self._environment_read.pending:
            return
        self.refresh_button.state(["disabled"])
        self.health_label.configure(style="DiagnosticStatus.TLabel")
        self.health_var.set("● 正在检查环境…")
        self._environment_read.start(
            partial(cached_environment_checks, self.paths, force=force), self._finish_refresh
        )

    def _finish_refresh(self, checks, error) -> None:
        self.refresh_button.state(["!disabled"])
        if error:
            logging.getLogger(__name__).warning("重新检查环境失败：%s", error)
            self.health_label.configure(style="Error.DiagnosticStatus.TLabel")
            self.health_var.set("✗ 重新检查失败，请重试。")
            return
        self._render(DiagnosticReport(checks))

    def _render(self, report: DiagnosticReport) -> None:
        self.report = report
        warnings = len(report.warnings)
        errors = len(report.errors)
        if errors:
            self.health_label.configure(style="Error.DiagnosticStatus.TLabel")
            self.health_var.set(f"✗ 发现 {errors} 项异常")
        elif warnings:
            self.health_label.configure(style="Warning.DiagnosticStatus.TLabel")
            self.health_var.set(f"⚠ 环境可用，有 {warnings} 项提醒")
        else:
            self.health_label.configure(style="Success.DiagnosticStatus.TLabel")
            self.health_var.set("✓ 未发现问题")
        self._summary_text = (f"{warnings} 提醒 · {errors} 异常  ·  {report.generated_at:%H:%M}"
                              if warnings or errors else f"检查于 {report.generated_at:%H:%M}")
        if self._copy_feedback_id is None:
            self.summary_var.set(self._summary_text)

        issues = [*report.errors, *report.warnings]
        self._visible_checks = issues
        self.check_list.delete(0, "end")
        for check in self._visible_checks:
            self.check_list.insert("end", f"{_STATUS_ICON[check.status]}  {check.name}")
            if not self._high_contrast:
                color = ERROR if check.status is DiagnosticLevel.ERROR else WARNING
                self.check_list.itemconfigure("end", foreground=color)

        if issues:
            self.check_list.configure(height=min(3, len(issues)))
            self.checks_frame.pack(fill="x", pady=(8, 4), before=self.actions)
            self.detail_label.pack(fill="x", pady=(2, 4), before=self.actions)
            self.check_list.selection_set(0)
            self._show_check(self._visible_checks[0])
        else:
            self.checks_frame.pack_forget()
            self.detail_label.pack_forget()
            self.detail_var.set("")

    def _show_selected(self, _event=None) -> None:
        selected = self.check_list.curselection()
        if selected and selected[0] < len(self._visible_checks):
            self._show_check(self._visible_checks[selected[0]])

    def _show_check(self, check: DiagnosticCheck) -> None:
        if check.status is DiagnosticLevel.OK:
            text = check.detail
        else:
            text = check.recommendation or check.detail
        self.detail_var.set(text)

    def _check_file(self) -> None:
        selected = filedialog.askopenfilename(title="选择要检查的文件", parent=self)
        if not selected:
            return
        self.file_button.configure(state="disabled", text="正在检查文件…")
        self._file_read.start(partial(diagnose_path, selected, require_write=True), self._finish_file_check)

    def _finish_file_check(self, report, error) -> None:
        self.file_button.configure(state="normal", text="检查文件…")
        if error:
            logging.getLogger(__name__).warning("检查文件失败：%s", error)
            messagebox.showerror("文件检查失败", "请确认文件可访问，然后重试。", parent=self)
        else:
            messagebox.showinfo("文件检查结果", report.summary(), parent=self)

    def _copy_report(self) -> None:
        if self.report is None:
            return
        self.clipboard_clear()
        self.clipboard_append(self.report.summary())
        self.update_idletasks()
        if self._copy_feedback_id is not None:
            self.after_cancel(self._copy_feedback_id)
        self.summary_var.set("诊断报告已复制")
        self._copy_feedback_id = self.after(1800, self._restore_summary)

    def _restore_summary(self) -> None:
        self._copy_feedback_id = None
        self.summary_var.set(self._summary_text)

    def destroy(self) -> None:
        if self._copy_feedback_id is not None:
            self.after_cancel(self._copy_feedback_id)
        super().destroy()
