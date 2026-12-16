from __future__ import annotations

from .ui.form import FormCard, date_row, validate_rows
from . import commands
from toolbox_task_output import TaskOutput
from toolbox_dates import WIND_FORECAST_DAYS, parse_date_input

import tkinter as tk
from datetime import date, timedelta
from tkinter import ttk

from .page_support import normalize_date_input
from .page_support import open_directory
from .runtime import TaskRegistry, ToolPaths, python_executable
from .widgets import ToolPage


class WindForecastPage(ToolPage):
    tool_id = 'wind-forecast'
    def __init__(self, parent: tk.Misc, paths: ToolPaths, registry: TaskRegistry) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="风力预测截图",
            actions_below_content=True,
        )
        self.paths = paths
        self.run_date = tk.StringVar(
            master=self, value=(date.today() + timedelta(days=1)).isoformat()
        )

        form = FormCard(self.content, text="抓取设置")
        form.grid(row=0, column=0, sticky="ew")
        self.scope_var = tk.StringVar(self)
        self.date_entry = date_row(form, row=0, label="运行日期", variable=self.run_date,
                                   width=18, hint=self.scope_var)
        self.run_date.trace_add("write", self._refresh_forecast_scope)
        self._refresh_forecast_scope()

        self.generate_button = ttk.Button(self.actions, text="生成截图", command=self.start_generate)
        output_button = ttk.Button(
            self.actions,
            text="打开输出目录",
            command=lambda: open_directory(self.paths.wind_forecast_output_dir),
        )
        self._output_directory = lambda: self.paths.wind_forecast_output_dir
        self.place_page_actions(self.generate_button, output_button)
        self.register_busy_widgets(self.generate_button)

    def _refresh_forecast_scope(self, *_args) -> None:
        try:
            start = parse_date_input(self.run_date.get())
            end = start + timedelta(days=WIND_FORECAST_DAYS - 1)
        except (ValueError, OverflowError):
            self.scope_var.set("请填写有效的预测起始日。")
            self.ready_summary.set("请核对运行日期")
            return
        self.scope_var.set(f"预期连续 7 天  {start} 至 {end}")
        self.ready_summary.set("")

    def build_generate_command(self, run_date: str) -> list[str]:
        return commands.dated_script(self.paths.wind_forecast, run_date)

    def _generation_finished(self, result: TaskOutput) -> None:
        files = result.outputs
        if not files and result.warnings:
            self.set_busy(False, "无数据")
            self.show_results(result.warnings[0])
        else:
            self.show_results(files[0].name if files else "7 天风力预测截图已生成。", files)

    def start_generate(self) -> None:
        if self.busy:
            return
        if not validate_rows(self.date_entry):
            return
        run_date = normalize_date_input(self.run_date.get())
        self.clear_log()
        self.run_process(
            self.build_generate_command(run_date),
            cwd=self.paths.wind_forecast_dir,
            status="正在抓取风力预测并生成截图...",
            structured=True, on_success=self._generation_finished,
        )

    def start_login(self) -> None:
        self.run_process(
            [python_executable(), str(self.paths.wind_forecast), "--login"],
            action="login", cwd=self.paths.wind_forecast_dir,
            status="正在打开风力预测登录窗口...",
        )
