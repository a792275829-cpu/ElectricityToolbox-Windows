from __future__ import annotations

from toolbox_ui_palette import FORM_PADDING
from toolbox_log_console import user_error_text

import tkinter as tk
import json
from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from toolbox_task_output import TaskOutput
from .file_dialogs import FileDialogState
from .page_support import DateInput, parse_date_input
from .page_support import add_path_row, open_directory
from .runtime import TaskRegistry, ToolPaths, python_executable
from .widgets import ToolPage
from .market_editor import MarketEditor, market_module


class MarketReportPage(ToolPage):
    tool_id = 'market-report'
    def __init__(self, parent: tk.Misc, paths: ToolPaths, registry: TaskRegistry) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="南方分公司电力市场日报",
            actions_below_content=True,
        )
        self.paths = paths
        self.file_dialogs = FileDialogState(paths.file_dialog_settings)
        self.report_date = tk.StringVar(master=self, value=date.today().isoformat())
        self.day_report = tk.StringVar(master=self, value=self.file_dialogs.last_file("market_report_d"))
        self.previous_report = tk.StringVar(master=self, value=self.file_dialogs.last_file("market_report_d1"))
        self.d2_report = tk.StringVar(master=self, value=self.file_dialogs.last_file("market_report_d2"))
        self.manual_market = tk.StringVar(master=self, value="")
        self.market_editor = None
        self._manual_date = self.current_report_date()
        self._manual_drafts: dict[date, str] = {}
        self.report_date.trace_add("write", self._switch_manual_date)

        form = ttk.LabelFrame(self.content, text="输入", padding=FORM_PADDING)
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="报告日期").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=5)
        date_row = ttk.Frame(form)
        date_row.grid(row=0, column=1, columnspan=2, sticky="w", pady=5)
        # 与其他页面共用同一套日期控件：点日期框弹出月历，也可直接粘贴日期。
        DateInput(date_row, textvariable=self.report_date, width=18).pack(side="left")
        self.manual_button = ttk.Button(date_row, text="手动填写数据", command=self.open_market_editor)
        self.manual_button.pack(side="left", padx=(8, 0))
        self.source_dates = [tk.StringVar(self) for _ in range(3)]
        buttons = []
        for row, label, variable, key in (
            (1, "D 日收益表", self.day_report, "market_report_d"),
            (2, "D-1 日收益表", self.previous_report, "market_report_d1"),
            (3, "D-2 日收益表", self.d2_report, "market_report_d2"),
        ):
            buttons.append(add_path_row(
                form, row=row, label=label, variable=variable,
                command=lambda value=variable, field=key: self.choose_file(value, field),
                button_text="选择文件", entry_width=12,
            ))
            ttk.Label(form, textvariable=self.source_dates[row - 1], style="Muted.TLabel").grid(
                row=row, column=3, sticky="w", padx=(8, 0)
            )

        self.run_button = ttk.Button(self.actions, text="生成日报", command=self.start_report)
        self.run_button.pack(side="left")
        ttk.Button(self.actions, text="打开输出目录", command=lambda: open_directory(paths.market_report_output_dir)).pack(
            side="left", padx=(8, 0)
        )
        self.result_editions = {
            role: ttk.Button(self.result, text=label)
            for role, label in (("preview", "打开手机预览版"), ("print", "打开打印版"))
        }
        for variable in (self.report_date, self.manual_market):
            variable.trace_add("write", self._refresh_input_summary)
        self._refresh_input_summary()
        self.register_busy_widgets(self.run_button, self.manual_button, *buttons)

    def _refresh_input_summary(self, *_args) -> None:
        self.manual_button.configure(text="编辑已填数据" if self.manual_market.get() else "手动填写数据")
        try:
            day = self.current_report_date()
        except (ValueError, OverflowError):
            for value in self.source_dates:
                value.set("")
            return
        for index, value in enumerate(self.source_dates):
            try:
                value.set((day - timedelta(days=index)).isoformat())
            except OverflowError:
                value.set("")

    def _show_report_results(self, result: TaskOutput) -> None:
        self.show_results("日报生成完成。")
        artifacts = dict(result.artifacts)
        for column, (role, button) in enumerate(self.result_editions.items(), start=1):
            path = artifacts.get(role)
            if path is not None:
                button.configure(command=lambda selected=path: self._open_result_path(selected))
                button.grid(row=0, column=column, sticky="e", padx=(8, 0))
            else:
                button.grid_remove()

    def clear_log(self) -> None:
        super().clear_log()
        for button in self.result_editions.values():
            button.grid_remove()

    def _switch_manual_date(self, *_):
        try:
            selected = self.current_report_date()
        except (ValueError, OverflowError):
            return
        if selected != self._manual_date:
            self._manual_date = selected
            self.manual_market.set(self._manual_drafts.get(selected, ""))

    def save_manual_market(self, data, *, report_date=None):
        selected = report_date if report_date is not None else self.current_report_date()
        draft = json.dumps(data, ensure_ascii=False) if data else ""
        if draft:
            self._manual_drafts[selected] = draft
        else:
            self._manual_drafts.pop(selected, None)
        if selected == self._manual_date:
            self.manual_market.set(draft)

    def current_report_date(self) -> date:
        """报告日期只按页面选择取值，不再回读 D 日收益表。"""
        text = self.report_date.get().strip()
        if not text:
            raise ValueError("请选择报告日期。")
        return parse_date_input(text)

    def open_market_editor(self):
        try:
            selected = self.current_report_date()
        except ValueError as exc:
            messagebox.showerror("输入错误", user_error_text(exc, fallback="请检查输入后重试。"), parent=self)
            return
        if self.market_editor is not None and self.market_editor.winfo_exists():
            self.market_editor.lift()
            return
        initial = json.loads(self.manual_market.get()) if self.manual_market.get() else {}
        self.market_editor = MarketEditor(
            self, selected, initial, lambda data: self.save_manual_market(data, report_date=selected),
        )

    def choose_file(self, variable: tk.StringVar, key: str) -> None:
        selected = filedialog.askopenfilename(
            parent=self, title="选择收益表 Excel", filetypes=[("Excel 工作簿", "*.xlsx")],
            initialdir=str(self.file_dialogs.initial_directory(key, variable.get())),
        )
        if selected:
            variable.set(selected)
            self.file_dialogs.remember_file(key, selected)

    def build_command(self) -> list[str]:
        variables = (self.day_report, self.previous_report, self.d2_report)
        if any(not variable.get().strip() for variable in variables):
            raise ValueError("请选择 D 日收益表、D-1 日收益表和 D-2 日收益表。")
        sources = [Path(variable.get().strip()) for variable in variables]
        missing = [str(source) for source in sources if not source.is_file()]
        if missing:
            raise ValueError("文件不存在：" + "、".join(missing))
        selected = self.current_report_date()
        command = [
            python_executable(), str(self.paths.market_report_runner), selected.isoformat(),
            "--day-report", str(sources[0]), "--previous-report", str(sources[1]),
            "--d2-report", str(sources[2]),
        ]
        if self.manual_market.get():
            data = market_module().normalize_manual_market(json.loads(self.manual_market.get()), selected)
            command.extend(["--manual-market", json.dumps(data, ensure_ascii=False)])
        return command

    def start_report(self) -> None:
        try:
            command = self.build_command()
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror("输入错误", user_error_text(exc, fallback="请检查输入后重试。"), parent=self)
            return
        self.clear_log()
        self.run_process(
            command, action='run', cwd=self.paths.market_report_dir, status="正在生成电力市场日报...",
            structured=True, on_success=self._show_report_results,
        )
