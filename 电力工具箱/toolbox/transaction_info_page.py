from __future__ import annotations

from . import commands

import tkinter as tk

from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .file_dialogs import FileDialogState
from .page_support import parse_date_input
from .ui.form import validate_rows
from .page_support import open_directory
from .runtime import TaskRegistry, ToolPaths, python_executable
from .workbook_ui import WorkbookUpdatePage
from toolbox_workbook_defaults import annual_workbook, default_workbook_directory


class TransactionInfoUpdatePage(WorkbookUpdatePage):
    tool_id = 'transaction-info'
    def __init__(
        self,
        parent: tk.Misc,
        paths: ToolPaths,
        registry: TaskRegistry,
        *,
        today: date | None = None,
    ) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="交易系统信息更新",
            actions_below_content=True,
        )
        self.paths = paths
        self.file_dialogs = FileDialogState(paths.file_dialog_settings)
        current_date = today or date.today()
        self.workbook = tk.StringVar(
            master=self, value=str(annual_workbook("transaction_info_workbook", today=current_date, settings=self.file_dialogs)),
        )
        self.start_date = tk.StringVar(master=self, value="")
        self.end_date = tk.StringVar(
            master=self, value=current_date.isoformat()
        )
        self.overwrite = tk.BooleanVar(master=self, value=True)
        self.create_backup = tk.BooleanVar(master=self, value=False)

        self.date_scope = tk.StringVar(self)
        self.build_update_form("日前日期范围", start_optional=True, hint=self.date_scope)
        self.add_workbook_target()
        self.add_write_options(
            rules_text=(
                "日前 D，实际 D-3，按日期接续更新 Sheet1。\n"
                "左侧日前：统调、B类、A类、地方电、粤港联络线；西电行保留但数值留空。\n"
                "日前 B 类直接取网站数值，不扣减实际西电。\n"
                "右侧实际：写入六类数据。每类依次为最大、最小、平均、总电量。"
            ),
        )
        for variable in (self.start_date, self.end_date):
            variable.trace_add("write", self._update_date_scope)
        self._update_date_scope()

        self.add_update_actions()

    def _update_date_scope(self, *_args) -> None:
        try:
            start = parse_date_input(self.start_date.get()) if self.start_date.get().strip() else None
            end = parse_date_input(self.end_date.get())
            ahead, actual = self._date_scopes(start, end)
        except (ValueError, OverflowError):
            self.date_scope.set("请核对日前日期范围。")
            return
        optional = " · 开始日期留空时自动补空并接续更新" if start is None else ""
        self.date_scope.set(f"日前 D  {ahead}\n实际 D-3  {actual}{optional}")

    @staticmethod
    def _date_scopes(start, end):
        if start is not None and start > end:
            raise ValueError("结束日期早于开始日期。")
        shift = timedelta(days=3)
        ahead = f"{start} 至 {end}" if start else f"从表内日期接续至 {end}"
        actual = f"{start - shift} 至 {end - shift}" if start else f"从表内日期接续至 {end - shift}"
        return ahead, actual

    def choose_workbook(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择交易系统信息收集工作簿",
            initialdir=str(
                self.file_dialogs.initial_directory(
                    "transaction_info_workbook", self.workbook.get()
                )
            ),
            filetypes=[("Excel 文件", "*.xlsx"), ("所有文件", "*.*")],
            parent=self,
        )
        if selected:
            self.workbook.set(selected)
            self.file_dialogs.remember_file("transaction_info_workbook", selected)

    def build_update_command(
        self,
        workbook: Path,
        end_date: date,
        *,
        start_date: date | None,
        create_backup: bool,
    ) -> list[str]:
        return commands.transaction_info(
            self.paths, workbook, end_date, start_date=start_date,
            create_backup=create_backup, overwrite=self.overwrite.get(),
        )

    def start_update(self) -> None:
        if self.busy or self._source_task_running():
            return
        if not validate_rows(self.dates, self.workbook_button):
            return
        workbook = Path(self.workbook.get().strip()).expanduser()
        start_text = self.start_date.get().strip()
        start_date = parse_date_input(start_text) if start_text else None
        end_date = parse_date_input(self.end_date.get())
        try:
            ahead, actual = self._date_scopes(start_date, end_date)
        except OverflowError:
            messagebox.showerror("日期范围错误", "日期过早，无法计算实际 D-3。", parent=self)
            return
        overwrite = self.overwrite.get()
        scope = f"目标工作表  Sheet1\n日前 D  {ahead}\n实际 D-3  {actual}"
        confirm = self.confirm_workbook_overwrite if overwrite else self.confirm_workbook_write
        options = {} if overwrite else {"overwrite": False}
        if not confirm((workbook,), scope, backup=self.create_backup.get(), **options):
            return
        self.clear_log()
        self.run_process(
            self.build_update_command(
                workbook,
                end_date,
                start_date=start_date,
                create_backup=self.create_backup.get(),
            ),
            action='run', cwd=self.paths.transaction_info_update_dir,
            status="正在抓取并更新交易系统信息收集表...",
            on_success=lambda _code: self.show_results("任务已完成，写入情况见运行日志。", (workbook,)),
        )

    def start_login(self) -> None:
        self.run_process(
            [
                python_executable(),
                str(self.paths.transaction_info_update),
                "--login",
                "--headed",
            ],
            action='login', cwd=self.paths.transaction_info_update_dir,
            status="正在打开交易系统登录窗口...",
        )

    def open_workbook_directory(self) -> None:
        workbook = Path(self.workbook.get().strip()).expanduser()
        open_directory(workbook.parent if workbook.parent.exists() else default_workbook_directory())
