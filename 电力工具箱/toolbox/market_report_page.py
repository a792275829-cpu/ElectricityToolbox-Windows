from __future__ import annotations
from toolbox_storage import market_report_stem

from toolbox_log_console import user_error_text

import tkinter as tk
import json
from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from toolbox_task_output import TaskOutput
from .ui.form import FormCard, date_row, validate_rows
from .ui.tokens import SP_2, px
from .file_dialogs import FileDialogState
from .page_support import parse_date_input
from .page_support import add_path_chip_row, open_directory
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

        form = FormCard(self.content, text="输入")
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        self.manual_hint = tk.StringVar(self)
        self.report_date_input = date_row(form, row=0, label="报告日期", variable=self.report_date,
                                          width=18, hint=self.manual_hint)
        self.manual_button = ttk.Button(form, text="手动填写数据", command=self.open_market_editor,
                                        style="SummaryLink.TButton")
        self.manual_button.grid(row=0, column=2, sticky="w", padx=(px(self, SP_2), 0))
        self.source_dates = [tk.StringVar(self) for _ in range(3)]
        self.source_buttons = []
        for row, label, variable, key in (
            (1, "D 日收益表", self.day_report, "market_report_d"),
            (2, "D-1 日收益表", self.previous_report, "market_report_d1"),
            (3, "D-2 日收益表", self.d2_report, "market_report_d2"),
        ):
            self.source_buttons.append(add_path_chip_row(
                form, row=row, label=label, variable=variable,
                command=lambda value=variable, field=key: self.choose_file(value, field),
                required=True, hint=self.source_dates[row - 1], placeholder=f"点击选择{label} Excel…",
            ))
        self.run_button = ttk.Button(self.actions, text="生成日报", command=self.start_report)
        output_button = ttk.Button(
            self.actions, text="打开输出目录", command=lambda: open_directory(paths.market_report_output_dir),
        )
        self._output_directory = lambda: paths.market_report_output_dir
        self.place_page_actions(self.run_button, output_button)
        self.source_workbooks = (self.day_report, self.previous_report, self.d2_report)
        for variable in (self.report_date, self.manual_market, *self.source_workbooks):
            variable.trace_add("write", self._refresh_input_summary)
        self._refresh_input_summary()
        self.register_busy_widgets(self.run_button, self.manual_button, *self.source_buttons)

    def _refresh_input_summary(self, *_args) -> None:
        self.manual_button.configure(text="编辑已填数据" if self.manual_market.get() else "手动填写数据")
        self.manual_hint.set("已保存本次手动填写的数据" if self.manual_market.get() else "")
        try:
            day = self.current_report_date()
        except (ValueError, OverflowError):
            for value in self.source_dates:
                value.set("")
            return
        for index, (value, source) in enumerate(zip(self.source_dates, self.source_workbooks)):
            try:
                datum = (day - timedelta(days=index)).isoformat()
                path = source.get().strip()
                status = "文件已就绪" if path and Path(path).is_file() else "未找到文件"
                value.set(f"目标日期 {datum} · {status}")
            except OverflowError:
                value.set("")

    def _show_report_results(self, result: TaskOutput) -> None:
        artifacts = dict(result.artifacts)
        preview, printed = artifacts.get("preview"), artifacts.get("print")
        labels = {path: label for path, label in ((preview, "打开手机预览版"), (printed, "打开打印版")) if path}
        self.show_results("日报生成完成。", (*result.outputs, *labels), primary=preview, labels=labels)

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
        if self.busy or self._source_task_running():
            return
        if not validate_rows(self.report_date_input, *self.source_buttons):
            return
        try:
            command = self.build_command()
        except (ValueError, RuntimeError) as exc:
            messagebox.showerror("输入错误", user_error_text(exc, fallback="请检查输入后重试。"), parent=self)
            return
        report_day = self.current_report_date().isoformat()
        directory = self.paths.market_report_output_dir / report_day
        targets = tuple(directory / f"{market_report_stem(report_day, print_edition=printed)}.pdf"
                        for printed in (False, True))
        existing = tuple(path for path in targets if path.exists())
        if existing and not self.confirm_submission("覆盖已有市场日报", "确认覆盖并生成",
                                                    (f"报告日期  {report_day}",), existing):
            return
        self.clear_log()
        self.run_process(
            command, action='run', cwd=self.paths.market_report_dir, status="正在生成电力市场日报...",
            structured=True, on_success=self._show_report_results,
        )
