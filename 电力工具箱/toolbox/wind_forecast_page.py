from __future__ import annotations

from . import commands
from toolbox_ui_palette import FORM_PADDING
from toolbox_task_output import TaskOutput

import tkinter as tk
from datetime import date, timedelta
from tkinter import messagebox, ttk

from .page_support import DateInput, DATE_INPUT_ERROR, normalize_date_input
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

        form = ttk.LabelFrame(self.content, text="抓取设置", padding=FORM_PADDING)
        form.grid(row=0, column=0, sticky="ew")
        ttk.Label(form, text="运行日期").grid(row=0, column=0, sticky="w")
        DateInput(form, textvariable=self.run_date, width=18).grid(
            row=0, column=1, sticky="w", padx=(8, 14)
        )

        self.generate_button = ttk.Button(self.actions, text="生成截图", command=self.start_generate)
        self.generate_button.pack(side="left")
        ttk.Button(
            self.actions,
            text="打开输出目录",
            command=lambda: open_directory(self.paths.wind_forecast_output_dir),
        ).pack(side="left", padx=(8, 0))
        self.register_busy_widgets(self.generate_button)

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
        run_date = self.run_date.get().strip()
        try:
            run_date = normalize_date_input(run_date)
        except ValueError:
            messagebox.showerror("日期格式错误", DATE_INPUT_ERROR, parent=self)
            return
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
