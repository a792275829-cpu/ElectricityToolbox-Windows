from __future__ import annotations

from . import commands, file_rules
from toolbox_ui_palette import FORM_PADDING
from toolbox_background_read import BackgroundRead
from toolbox_log_console import user_error_text
from .upload_service import copy_upload_file, run_group_upload_with_staging

import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import tkinter as tk
from toolbox_task_output import TaskOutput
from toolbox_choices import OptionCheckbutton, SettingCheckbutton

from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from toolbox_storage import data_path
from toolbox_workbook_defaults import annual_workbook
from toolbox_trade_batch import plan_batch_outputs, iter_batch_reports
from .file_dialogs import FileDialogState
from .runtime import (
    TaskRegistry,
    ToolPaths,
    load_module,
    python_executable,
    utf8_environment,
)
from .widgets import ToolPage
from .tool_contracts import WORKBOOK_PREVIEW_ACTION
from .tasks import CancellationToken
from .section_analysis_page import SectionAnalysisPage
from .daily_pdf_page import DailyPdfParserPage
from .wind_forecast_page import WindForecastPage
from .spot_price_page import SpotPriceUpdatePage
from .transaction_info_page import TransactionInfoUpdatePage
from .power_benefit_page import PowerBenefitUpdatePage
from .market_report_page import MarketReportPage
from .summary_upload_page import SummaryUploadPage
from .private_batch_upload_page import PrivateBatchUploadPage
from .page_support import DateInput, DATE_INPUT_ERROR, add_date_row, normalize_date_input, parse_date_input
from .page_support import (
    add_path_row as _add_path_row,
    clearing_file_date,
    confirm_clear_files,
    show_file_list_scrollbar,
    default_review_folder_for_date,
    default_review_root,
    open_directory as _open_directory,
)


def _file_dialog_state(paths: ToolPaths) -> FileDialogState:
    """Keep lightweight test doubles compatible with the shared dialog state."""
    settings_path = getattr(paths, "file_dialog_settings", None)
    if settings_path is None:
        settings_path = Path(getattr(paths, "group_upload_dir", Path.cwd())) / "file_dialog_settings.json"
    return FileDialogState(settings_path)






class OnlineEnergyPage(ToolPage):
    tool_id = 'online-energy'
    def __init__(
        self, parent: tk.Misc, paths: ToolPaths, registry: TaskRegistry
    ) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="导出上网电量",
            actions_below_content=True,
        )
        self.paths = paths
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.start_date = tk.StringVar(master=self, value=yesterday)
        self.end_date = tk.StringVar(master=self, value=yesterday)

        form = ttk.LabelFrame(self.content, text="导出设置", padding=FORM_PADDING)
        form.grid(row=0, column=0, sticky="ew")
        dates = add_date_row(form, row=0, label="导出日期",
                             start_variable=self.start_date, end_variable=self.end_date)

        actions = self.actions
        self.export_button = ttk.Button(
            actions, text="开始导出", command=self.start_export
        )
        self.export_button.pack(side="left")
        ttk.Button(
            actions,
            text="打开输出目录",
            command=lambda: _open_directory(self.paths.online_energy_output_dir),
        ).pack(side="left", padx=(8, 0))
        self.register_busy_widgets(self.export_button, dates.start_entry, dates.end_entry)

    def build_export_command(self, start_date: str, end_date: str) -> list[str]:
        return commands.dated_range_script(self.paths.online_energy, start_date, end_date)

    def start_export(self) -> None:
        try:
            start_date = normalize_date_input(self.start_date.get().strip())
            end_date = normalize_date_input(self.end_date.get().strip())
        except ValueError:
            messagebox.showerror(
                "日期格式错误", DATE_INPUT_ERROR, parent=self
            )
            return
        if end_date < start_date:
            messagebox.showerror(
                "日期范围错误", "结束日期不能早于开始日期。", parent=self
            )
            return
        self.clear_log()
        status = (
            f"正在导出 {start_date} 上网电量..."
            if start_date == end_date
            else f"正在导出 {start_date} 至 {end_date} 上网电量..."
        )
        self.run_process(
            self.build_export_command(start_date, end_date),
            action='run', cwd=self.paths.online_energy_dir,
            status=status,
            structured=True, on_success=self._export_finished,
        )

    def _export_finished(self, result: TaskOutput) -> None:
        files = result.outputs
        self.show_results(f"已导出 {len(files)} 份上网电量工作簿。" if files else "上网电量导出完成。", files)

    def start_login(self) -> None:
        self.run_process(
            [python_executable(), str(self.paths.online_energy), "--login"],
            action='login', cwd=self.paths.online_energy_dir,
            status="正在打开登录窗口...",
        )


class TradeAnalysisPage(ToolPage):
    tool_id = 'trade-analysis'
    def __init__(
        self, parent: tk.Misc, paths: ToolPaths, registry: TaskRegistry
    ) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="出力受限分析",
            actions_below_content=True,
        )
        self.paths = paths
        self.file_dialogs = _file_dialog_state(paths)
        self.files: list[Path] = []
        self.output_dir = tk.StringVar(master=self, value=str(Path.home() / "Downloads"))

        list_frame = ttk.LabelFrame(self.content, text="待分析文件", padding=FORM_PADDING)
        list_frame.grid(row=0, column=0, sticky="ew")
        list_frame.columnconfigure(0, weight=1)
        file_actions = ttk.Frame(list_frame)
        file_actions.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        add = ttk.Button(file_actions, text="添加文件", command=self.add_files)
        add.pack(side="left")
        match = ttk.Button(file_actions, text="自动匹配 D 和 D-2", command=self.auto_match_files)
        match.pack(side="left", padx=(6, 0))
        remove = ttk.Button(file_actions, text="移除选中", command=self.remove_selected)
        remove.pack(side="left", padx=(6, 0))
        clear = ttk.Button(file_actions, text="清空列表", command=self.clear_files)
        clear.pack(side="left", padx=(6, 0))
        self.listbox = tk.Listbox(list_frame, selectmode=tk.EXTENDED, height=4, width=1)
        self.listbox.grid(row=1, column=0, sticky="ew")
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.listbox.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.listbox.configure(yscrollcommand=scroll.set)
        self.file_summary = tk.StringVar(self)
        ttk.Label(list_frame, textvariable=self.file_summary, style="Muted.TLabel").grid(
            row=2, column=0, sticky="w", pady=(6, 0)
        )
        self._file_list_buttons = (remove, clear)
        self.listbox.bind("<<ListboxSelect>>", lambda _event: self._refresh_file_count())
        self.listbox.bind("<Delete>", lambda _event: self.remove_selected())
        show_file_list_scrollbar(self.listbox, list_frame, row=3)
        self.set_files(self.file_dialogs.last_files("trade_analysis_input"))

        output = ttk.Frame(self.content)
        output.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        browse = _add_path_row(
            output,
            row=0,
            label="输出目录",
            variable=self.output_dir,
            command=self.choose_output_dir,
            button_text="选择目录",
        )

        self.run_button = ttk.Button(self.actions, text="开始分析", command=self.start_analysis)
        self.run_button.pack(side="left")
        ttk.Button(
            self.actions, text="打开输出目录",
            command=lambda: _open_directory(Path(self.output_dir.get())),
        ).pack(side="left", padx=(8, 0))
        self.register_busy_widgets(self.run_button, browse, add, match, remove, clear)

    @staticmethod
    def find_clearing_files_for_dates(
        today: date,
        downloads_dir: Path | None = None,
    ) -> list[Path]:
        return file_rules.find_clearing_files_for_dates(today, downloads_dir)

    def set_files(self, paths: list[Path]) -> None:
        self.files = list(paths)
        self.listbox.delete(0, "end")
        self._refresh_file_count()
        for path in self.files:
            self.listbox.insert("end", f"{path.name} ({path.parent})")

    def set_busy(self, busy: bool, status: str = "") -> None:
        super().set_busy(busy, status)
        self.listbox.configure(state="disabled" if busy else "normal")
        self._refresh_file_count()

    def _refresh_file_count(self) -> None:
        remove, clear = self._file_list_buttons
        remove.state(["!disabled" if not self.busy and self.listbox.curselection() else "disabled"])
        clear.state(["!disabled" if not self.busy and self.files else "disabled"])
        self.file_summary.set(f"已添加 {len(self.files)} 份出清文件" if self.files else "未添加文件")

    def auto_match_files(self) -> None:
        matches = self.find_clearing_files_for_dates(date.today())
        if not matches:
            messagebox.showwarning(
                "未找到文件",
                "Downloads 中未找到 D 和 D-2 的出清情况 Excel。",
                parent=self,
            )
            return
        self.set_files(matches)
        today = date.today()
        by_date = {file_rules.clearing_file_date(path): path.name for path in matches}
        self.file_summary.set("\n".join(
            f"{label}（{day:%Y-%m-%d}）  {by_date.get(day, '未匹配')}"
            for label, day in (("D", today), ("D-2", today - timedelta(days=2)))
        ))
        self.append_log("自动匹配文件：")
        for path in matches:
            self.append_log(str(path))

    def add_files(self) -> None:
        selected = filedialog.askopenfilenames(
            title="选择出清 Excel 文件",
            initialdir=str(self.file_dialogs.initial_directory("trade_analysis_input")),
            filetypes=[("Excel 文件", "*.xlsx"), ("所有文件", "*.*")],
            parent=self,
        )
        existing = {path.resolve() for path in self.files}
        for item in selected:
            path = Path(item)
            if path.resolve() not in existing:
                self.files.append(path)
                self.listbox.insert("end", f"{path.name} ({path.parent})")
                existing.add(path.resolve())
        if selected:
            self._refresh_file_count()
            self.file_dialogs.remember_files("trade_analysis_input", self.files)

    def remove_selected(self) -> None:
        if self.busy:
            return
        indices = self.listbox.curselection()
        for index in reversed(indices):
            del self.files[index]
            self.listbox.delete(index)
        if indices:
            self._refresh_file_count()
            self.file_dialogs.remember_files("trade_analysis_input", self.files)

    def clear_files(self) -> None:
        if self.busy or not confirm_clear_files(self, len(self.files)):
            return
        self.set_files([])
        self.file_dialogs.remember_files("trade_analysis_input", self.files)

    def choose_output_dir(self) -> None:
        selected = filedialog.askdirectory(
            title="选择输出目录",
            initialdir=str(
                self.file_dialogs.initial_directory(
                    "trade_analysis_output", self.output_dir.get()
                )
            ),
            parent=self,
        )
        if selected:
            self.output_dir.set(selected)
            self.file_dialogs.remember_directory("trade_analysis_output", selected)

    def start_analysis(self) -> None:
        if not self.files:
            messagebox.showwarning(
                "缺少文件", "请先添加至少一个 Excel 文件。", parent=self
            )
            return
        output_dir = Path(self.output_dir.get().strip())
        selected_files = list(self.files)
        try:
            plan_batch_outputs(selected_files, output_dir)
        except ValueError as exc:
            messagebox.showerror("输出文件冲突", user_error_text(exc), parent=self)
            return
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("无法创建输出目录", user_error_text(exc, fallback="请检查输出路径和访问权限。"), parent=self)
            return
        self.clear_log()

        def worker() -> list[Path]:
            module = load_module("toolbox_trade_analysis", self.paths.trade_analysis)
            outputs: list[Path] = []
            for source, output, _, _ in iter_batch_reports(selected_files, output_dir, module.generate_report):
                outputs.append(output)
                self.append_log(f"完成：{source.name} -> {output.name}")
            return outputs

        self.run_in_thread(
            worker,
            action="run", status="正在生成分析报告...",
            on_success=lambda outputs: self.show_results(f"已生成 {len(outputs)} 份分析报告。", outputs),
        )


class ReportPage(ToolPage):
    tool_id = 'report'
    def __init__(
        self, parent: tk.Misc, paths: ToolPaths, registry: TaskRegistry
    ) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="早报生成",
            actions_below_content=True,
        )
        self.paths = paths
        self.file_dialogs = _file_dialog_state(paths)
        self.report_date = tk.StringVar(master=self, value=date.today().isoformat())
        self.online_workbook = tk.StringVar(master=self, value=self.file_dialogs.last_file("report_online"))
        self.day_ahead_workbook = tk.StringVar(master=self, value=self.file_dialogs.last_file("report_day_ahead"))
        self.daily_workbook = tk.StringVar(master=self, value=self.file_dialogs.last_file("report_daily"))
        self.template_report = tk.StringVar(master=self, value=self.file_dialogs.last_file("report_template"))
        self.fetch_data = tk.BooleanVar(master=self, value=True)
        self.generate_word = tk.BooleanVar(master=self, value=True)

        form = ttk.LabelFrame(self.content, text="报告日期与数据源", padding=FORM_PADDING)
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="报告日期").grid(row=0, column=0, sticky="w", pady=4)
        date_row = ttk.Frame(form)
        date_row.grid(row=0, column=1, columnspan=3, sticky="w", pady=4)
        DateInput(date_row, textvariable=self.report_date, width=18).pack(side="left")
        auto_button = ttk.Button(date_row, text="按日期自动匹配 Excel", command=self.auto_fill)
        auto_button.pack(side="left", padx=(8, 0))
        browse_buttons = [
            _add_path_row(
                form,
                row=1,
                label="报告日（日前电量/价格）",
                variable=self.day_ahead_workbook,
                command=lambda: self.choose_excel(self.day_ahead_workbook, "report_day_ahead"),
                entry_width=12,
            ),
            _add_path_row(
                form,
                row=2,
                label="前一日（上网电量）",
                variable=self.online_workbook,
                command=lambda: self.choose_excel(self.online_workbook, "report_online"),
                entry_width=12,
            ),
            _add_path_row(
                form,
                row=3,
                label="前两日（日清数据）",
                variable=self.daily_workbook,
                command=lambda: self.choose_excel(self.daily_workbook, "report_daily"),
                entry_width=12,
            ),
            _add_path_row(
                form,
                row=4,
                label="Word 模板（可选）",
                variable=self.template_report,
                command=self.choose_template,
                entry_width=12,
            ),
        ]

        self.source_day_labels = [tk.StringVar(self) for _ in range(3)]
        for row, variable in enumerate(self.source_day_labels, start=1):
            ttk.Label(form, textvariable=variable, style="Muted.TLabel").grid(
                row=row, column=3, sticky="w", padx=(8, 0))
        self.word_inputs = [widget for row in range(1, 5) for widget in form.grid_slaves(row=row)]
        options = ttk.Frame(self.content)
        options.grid(row=1, column=0, sticky="w", pady=(8, 0))
        OptionCheckbutton(
            options, text="抓取网站数据并汇总 Excel", variable=self.fetch_data
        ).pack(side="left")
        OptionCheckbutton(
            options, text="生成 Word 报告", variable=self.generate_word
        ).pack(side="left", padx=(16, 0))

        actions = self.actions
        self.run_button = ttk.Button(
            actions, text="开始生成", command=self.start_report
        )
        self.run_button.pack(side="left")
        ttk.Button(
            actions,
            text="打开输出目录",
            command=lambda: _open_directory(data_path(self.paths.report_root / "输出")),
        ).pack(side="left", padx=(8, 0))
        self.auto_match_button = auto_button
        for variable in (self.report_date, self.generate_word):
            variable.trace_add("write", self._refresh_sources)
        self._refresh_sources()
        self.register_busy_widgets(
            self.run_button, auto_button, *browse_buttons
        )

    def _refresh_sources(self, *_args) -> None:
        if not self.generate_word.get():
            for widget in self.word_inputs:
                widget.grid_remove()
            self.auto_match_button.pack_forget()
            self.refresh_viewport()
            return

        for widget in self.word_inputs:
            widget.grid()
        self.auto_match_button.pack(side="left", padx=(8, 0))
        try:
            previous_day, report_day, daily_day = self.source_dates(self.report_date.get().strip())
            dates = [value.isoformat() for value in (report_day, previous_day, daily_day)]
        except (ValueError, OverflowError):
            dates = [""] * len(self.source_day_labels)
        for label, value in zip(self.source_day_labels, dates):
            label.set(value)
        self.refresh_viewport()

    @staticmethod
    def source_dates(value: str) -> tuple[date, date, date]:
        report_day = parse_date_input(value)
        return report_day - timedelta(days=1), report_day, report_day - timedelta(days=2)

    def build_word_command(
        self,
        report_date: str,
        online: Path,
        day_ahead: Path,
        daily: Path,
        template: Path | None,
    ) -> list[str]:
        return commands.word_report(self.paths, report_date, online, day_ahead, daily, template)

    @staticmethod
    def find_workbook_for_day(target_day: date, *, scan: dict[date, Path] | None = None) -> Path | None:
        return file_rules.find_workbook_for_day(target_day, scan=scan)

    def auto_fill(self) -> None:
        try:
            target_dates = self.source_dates(self.report_date.get().strip())
        except ValueError:
            messagebox.showerror(
                "日期格式错误", DATE_INPUT_ERROR, parent=self
            )
            return
        variables = (
            self.online_workbook,
            self.day_ahead_workbook,
            self.daily_workbook,
        )
        missing: list[str] = []
        scan = file_rules.scan_clearing_files()
        for variable, target_day in zip(variables, target_dates):
            workbook = self.find_workbook_for_day(target_day, scan=scan)
            if workbook is None:
                missing.append(target_day.isoformat())
            else:
                variable.set(str(workbook))
        if missing:
            messagebox.showwarning(
                "部分文件未找到",
                "Downloads 中未找到日期：" + "、".join(missing),
                parent=self,
            )

    def choose_excel(self, variable: tk.StringVar, key: str) -> None:
        selected = filedialog.askopenfilename(
            title="选择 Excel 文件",
            initialdir=str(
                self.file_dialogs.initial_directory(key, variable.get())
            ),
            filetypes=[("Excel 文件", "*.xlsx"), ("所有文件", "*.*")],
            parent=self,
        )
        if selected:
            variable.set(selected)
            self.file_dialogs.remember_file(key, selected)

    def choose_template(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择 Word 模板",
            initialdir=str(
                self.file_dialogs.initial_directory(
                    "report_template", self.template_report.get()
                )
            ),
            filetypes=[("Word 文件", "*.docx"), ("所有文件", "*.*")],
            parent=self,
        )
        if selected:
            self.template_report.set(selected)
            self.file_dialogs.remember_file("report_template", selected)

    def _execute_command(self, command: list[str], token: CancellationToken) -> TaskOutput:
        self.append_log(f"> {' '.join(command)}")
        return self.run_output_command(command, self.paths.report_scripts_dir, token)

    def start_report(self) -> None:
        report_date = self.report_date.get().strip()
        try:
            report_date = normalize_date_input(report_date)
        except ValueError:
            messagebox.showerror(
                "日期格式错误", DATE_INPUT_ERROR, parent=self
            )
            return
        if not self.fetch_data.get() and not self.generate_word.get():
            messagebox.showerror("未选择任务", "请至少选择一个任务。", parent=self)
            return

        commands: list[list[str]] = []
        if self.fetch_data.get():
            commands.append(
                [
                    python_executable(),
                    str(self.paths.report_scripts_dir / "fetch_daily_data.py"),
                    report_date,
                ]
            )
        if self.generate_word.get():
            raw_paths = [
                self.online_workbook.get().strip(),
                self.day_ahead_workbook.get().strip(),
                self.daily_workbook.get().strip(),
            ]
            if any(not item for item in raw_paths):
                messagebox.showerror(
                    "缺少数据源", "生成 Word 报告需要选择三个 Excel 文件。", parent=self
                )
                return
            source_paths = [Path(item) for item in raw_paths]
            missing = [path for path in source_paths if not path.is_file()]
            template_text = self.template_report.get().strip()
            template = Path(template_text) if template_text else None
            if template is not None and not template.is_file():
                missing.append(template)
            if missing:
                messagebox.showerror(
                    "文件不存在",
                    "\n".join(str(path) for path in missing),
                    parent=self,
                )
                return
            commands.append(
                self.build_word_command(
                    report_date,
                    source_paths[0],
                    source_paths[1],
                    source_paths[2],
                    template,
                )
            )
        self.clear_log()

        def worker(token: CancellationToken) -> TaskOutput:
            results = []
            for command in commands:
                token.raise_if_cancelled()
                results.append(self._execute_command(command, token))
            return TaskOutput.combine(results)

        self.run_in_thread(
            worker,
            action="run", status="正在生成报告...",
            on_success=lambda result: self.show_results(
                f"早报生成已完成 {len(commands)} 个步骤。", result.outputs,
            ),
        )


class GroupUploadPage(ToolPage):
    tool_id = 'group-upload'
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
            title="上传集团每日数据",
            actions_below_content=True,
        )
        self.paths = paths
        self.file_dialogs = _file_dialog_state(paths)
        self.selected_paths: list[Path] = []
        self.selection_var = tk.StringVar(master=self, value="未选择文件")
        self.summary_var = tk.StringVar(
            master=self, value="请选择能销数据；省内数据由内置模板自动生成。"
        )
        self.force = tk.BooleanVar(master=self, value=False)

        panel = ttk.LabelFrame(self.content, text="待上传文件", padding=FORM_PADDING)
        panel.grid(row=0, column=0, sticky="ew")
        self.choose_button = ttk.Button(panel, text="选择能销文件", command=self.choose_files)
        self.choose_button.pack(anchor="w", pady=(0, 8))
        ttk.Label(panel, textvariable=self.summary_var).pack(anchor="w")
        ttk.Label(
            panel,
            textvariable=self.selection_var,
            justify="left",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(8, 0))

        actions = self.actions
        self.upload_button = ttk.Button(
            actions, text="开始上传", command=self.confirm_upload
        )
        self.upload_button.pack(side="left")
        overwrite = SettingCheckbutton(actions, text="已上传数据也覆盖", variable=self.force)
        overwrite.pack(side="left", padx=(12, 0))
        self.register_busy_widgets(self.choose_button, self.upload_button, overwrite)
        self._initial_files_read = BackgroundRead(self)
        self._load_initial_files(self.file_dialogs.last_files("group_upload_input"), today or date.today())

    def _load_initial_files(self, previous: list[Path], today: date) -> None:
        upload_dir = self.paths.group_upload_dir
        script = self.paths.group_upload
        validate = self._validate_files

        def read():
            candidate = previous
            if not candidate:
                match = file_rules.find_latest_energy_file_for_date(today, upload_dir)
                candidate = [match] if match else []
            if not candidate:
                return None
            try:
                return candidate, validate(script, candidate), None
            except (ValueError, OSError) as exc:
                return candidate, None, exc

        def ready(result, error):
            if error:
                self.append_log("无法读取上次选择的能销文件，请手动选择。")
            elif result is not None:
                candidate, validated, problem = result
                if problem is None:
                    self._show_validated_files(*validated)
                    if not previous:
                        self.append_log(f"已自动匹配D-2能销文件：{candidate[0].name}")
                else:
                    self._show_file_error(candidate, problem)

        self._initial_files_read.start(read, ready)

    @staticmethod
    def find_latest_energy_file_for_date(
        today: date,
        upload_dir: Path,
    ) -> Path | None:
        return file_rules.find_latest_energy_file_for_date(today, upload_dir)

    @staticmethod
    def _validate_files(script, paths):
        if len(paths) != 1:
            raise ValueError("请选择一个能销数据文件，省内数据由内置模板自动生成。")
        return load_module("toolbox_group_upload", script).prepare_upload_files(paths)

    def apply_selected_paths(self, paths: list[Path]) -> None:
        self._initial_files_read.cancel()
        try:
            validated = self._validate_files(self.paths.group_upload, paths)
        except (ValueError, OSError) as exc:
            self._show_file_error(paths, exc)
            raise
        self._show_validated_files(*validated)

    def _show_file_error(self, paths, error):
        self.selected_paths = []
        self.selection_var.set("\n".join(path.name for path in paths))
        reason = user_error_text(error, fallback="无法读取文件，请确认文件可访问后重试。")
        self.summary_var.set(f"文件校验失败：{reason}")

    def _show_validated_files(self, target_date, uploads):
        self.selected_paths = [item.path for item in uploads if item.kind == "能销"]
        self.selection_var.set(
            "\n".join(
                f"{'能销数据已校验' if item.kind == '能销' else '省内数据将按模板生成'}：{item.path.name}"
                for item in uploads
            )
        )
        self.summary_var.set(f"已识别日期：{target_date}；目标省份：广东省")

    def auto_select_energy_file(self, today: date) -> None:
        match = self.find_latest_energy_file_for_date(today, self.paths.group_upload_dir)
        if match is None:
            return
        try:
            self.apply_selected_paths([match])
        except Exception as exc:
            self.append_log(f"自动匹配能销文件失败：{exc}")
            return
        self.append_log(f"已自动匹配D-2能销文件：{match}")

    def build_upload_command(
        self, paths: list[Path], *, force: bool
    ) -> list[str]:
        command = [
            python_executable(),
            str(self.paths.group_upload),
            *(str(path) for path in paths),
        ]
        if force:
            command.append("--force")
        return command

    def choose_files(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择能销数据（省内数据内置，无需选择）",
            initialdir=str(
                self.file_dialogs.initial_directory("group_upload_input")
            ),
            filetypes=[("Excel 文件", "*.xlsx *.xls"), ("所有文件", "*.*")],
            parent=self,
        )
        if not selected:
            return
        paths = [Path(selected)]
        try:
            self.apply_selected_paths(paths)
        except (ValueError, OSError):
            return
        self.file_dialogs.remember_file("group_upload_input", selected)

    def confirm_upload(self) -> None:
        if not self.selected_paths:
            messagebox.showwarning("缺少文件", "请先选择上传文件。", parent=self)
            return
        if not messagebox.askokcancel(
            "确认上传",
            f"{self.summary_var.get()}\n\n{self.selection_var.get()}\n\n"
            + ("将重新导入已上传的数据。" if self.force.get() else "已上传的数据将在查询后跳过。"),
            parent=self,
        ):
            return
        self.clear_log()
        selected_paths = list(self.selected_paths)
        force = self.force.get()

        def upload() -> None:
            module = load_module("toolbox_group_upload", self.paths.group_upload)
            old_sink = module.LOG_SINK
            module.LOG_SINK = self.append_log
            try:
                run_group_upload_with_staging(
                    module,
                    selected_paths,
                    force=force,
                    on_log=self.append_log,
                )
            finally:
                module.LOG_SINK = old_sink

        self.run_in_thread(
            upload,
            action="run", status="正在上传集团每日数据...",
            on_success=lambda _result: self.show_results("集团每日数据处理完成，上传与跳过明细见运行日志。"),
        )

    def start_login(self) -> None:
        self.run_process(
            [python_executable(), str(self.paths.group_upload), "--login"],
            action="login", cwd=self.paths.group_upload_dir,
            status="正在打开登录窗口...",
        )


class MarketTableUpdatePage(ToolPage):
    tool_id = 'market-table'
    MAPPING_DESCRIPTIONS = (
        "现货运行日报 > 市场负荷信息 > 日前：来源日期为基准日期 D；写入 基准年份的市场情况 工作表对应日期行 B:U。",
        "现货运行日报 > 日前市场 > 发电侧申报均价起 12 项：来源日期为基准日期 D-1；写入 基准年份的市场情况 工作表对应日期行 V:AG。",
        "现货运行日报 > 市场负荷信息 > 实际：来源日期为基准日期 D-2；写入 基准年份的市场情况 工作表对应日期行 AH:BA。",
        "现货运行日报 > 实时市场 > 发电侧成交电量、发电侧加权均价、燃煤平均成交电价、燃气平均成交电价：来源日期为基准日期 D-2；写入 基准年份的市场情况 工作表对应日期行 BB:BE。",
        "现货运行日报 > 发电侧结算 > 12 项：来源日期为基准日期 D-6；写入 基准年份的市场情况 工作表对应日期行 BF:BQ。",
        "现货运行日报 > 用电侧结算 > 7 项：来源日期为基准日期 D-6；写入 基准年份的市场情况 工作表对应日期行 BR:BX。",
        "现货基础信息报送 > 机组成本信息 > 单位变动成本对应电价：来源日期为基准日期 D；写入 基准年份的运行方式及成本 工作表对应日期行 N:X。",
        "省内现货交易 > 市场行情看板 > 在线机组数、省内机组预测检修容量：来源日期为基准日期 D；写入 基准年份的运行方式及成本 工作表对应日期行 AA、AE。",
        "公有数据管理 > 现货分时分类型出清电量 > 日前：燃煤取 23:00 开机台数，燃气取全天开机台数最大值；来源日期为基准日期 D；写入 基准年份的运行方式及成本 工作表对应日期行 AB:AC。",
        "运行方式及成本 > 机组运行方式：来源日期为基准日期 D-1；复制 B:M 到基准日期 D 对应日期行 B:M。",
    )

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
            title="市场表更新",
            actions_below_content=True,
        )
        self.paths = paths
        self.file_dialogs = _file_dialog_state(paths)
        current_date = today or date.today()
        default_date = current_date.isoformat()
        self.start_date = tk.StringVar(master=self, value=default_date)
        self.end_date = tk.StringVar(master=self, value=default_date)
        self.workbook = tk.StringVar(
            master=self,
            value=str(annual_workbook("market_workbook", today=current_date, settings=self.file_dialogs)),
        )
        self.overwrite = tk.BooleanVar(master=self, value=True)
        self.create_backup = tk.BooleanVar(master=self, value=True)

        form = ttk.LabelFrame(self.content, text="更新设置", padding=FORM_PADDING)
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        dates = add_date_row(form, row=0, label="基准日期范围",
                             start_variable=self.start_date, end_variable=self.end_date)
        browse = _add_path_row(
            form,
            row=1,
            label="市场 Excel",
            variable=self.workbook,
            command=self.choose_workbook,
            button_text="选择文件",
        )
        options = ttk.Frame(form)
        options.grid(row=2, column=0, columnspan=3, sticky="w", pady=(5, 0))
        SettingCheckbutton(options, text="覆盖非空单元格", variable=self.overwrite).pack(side="left")
        SettingCheckbutton(options, text="写入前生成时间戳备份",
                           variable=self.create_backup).pack(side="left", padx=(16, 0))

        mapping = self.disclosure(self.content, 1, "更新口径")
        mapping.columnconfigure(0, weight=1)
        mapping.rowconfigure(0, weight=1)

        self.mapping_text = tk.Text(
            mapping,
            width=1,
            height=8,
            wrap="word",
            font="TkTextFont",
            borderwidth=0,
            padx=4,
            pady=4,
        )
        self.mapping_text.grid(row=0, column=0, sticky="nsew")
        self.mapping_scrollbar = ttk.Scrollbar(
            mapping, orient="vertical", command=self.mapping_text.yview
        )
        self.mapping_scrollbar.grid(row=0, column=1, sticky="ns")
        self.mapping_text.configure(yscrollcommand=self.mapping_scrollbar.set)
        for index, description in enumerate(self.MAPPING_DESCRIPTIONS, start=1):
            self.mapping_text.insert("end", f"{index}. {description}\n")
        self.mapping_text.configure(state="disabled")

        actions = self.actions
        self.update_button = ttk.Button(
            actions, text="开始更新", command=self.start_update
        )
        self.update_button.pack(side="left")
        preview = ttk.Button(actions, text=WORKBOOK_PREVIEW_ACTION[1],
                             command=lambda: self.start_update(dry_run=True))
        preview.pack(side="left", padx=(8, 0))
        self.register_busy_widgets(browse, self.update_button, preview, dates.start_entry, dates.end_entry,
                                   *(child for child in form.winfo_children() if isinstance(child, ttk.Entry)),
                                   *options.winfo_children())

    def build_update_command(self, start_date: date, workbook: Path, *,
                             end_date: date | None = None, dry_run: bool = False) -> list[str]:
        return commands.market_table(
            self.paths, start_date, workbook, end_date=end_date,
            overwrite=self.overwrite.get(), create_backup=self.create_backup.get(), dry_run=dry_run,
        )

    def choose_workbook(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择市场 Excel",
            initialdir=str(
                self.file_dialogs.initial_directory("market_workbook", self.workbook.get())
            ),
            filetypes=[("Excel 文件", "*.xlsx"), ("所有文件", "*.*")],
            parent=self,
        )
        if selected:
            self.workbook.set(selected)
            self.file_dialogs.remember_file("market_workbook", selected)

    def start_update(self, *, dry_run: bool = False) -> None:
        try:
            start_date = parse_date_input(self.start_date.get())
            end_date = parse_date_input(self.end_date.get())
        except ValueError:
            messagebox.showerror(
                "日期格式错误", DATE_INPUT_ERROR, parent=self
            )
            return
        if end_date < start_date:
            messagebox.showerror("日期范围错误", "结束日期不能早于开始日期。", parent=self)
            return
        workbook = Path(self.workbook.get().strip()).expanduser()
        if not workbook.is_file():
            messagebox.showerror(
                "文件无效", f"请选择有效 Excel 文件：\n{workbook}", parent=self
            )
            return
        if not dry_run and self.overwrite.get() and not self.confirm_workbook_overwrite(
            (workbook,), f"基准日期  {start_date} 至 {end_date}", backup=self.create_backup.get(),
        ):
            return
        self.clear_log()
        self.run_process(
            self.build_update_command(start_date, workbook, end_date=end_date, dry_run=dry_run),
            action="preview" if dry_run else "run", cwd=self.paths.market_table_update_dir,
            status="正在预览市场表变更..." if dry_run else "正在更新市场表...",
            structured=True,
            on_success=lambda result: self.show_results(
                "预览完成，待写变更见运行日志。" if dry_run else "市场表更新任务已完成。", result.outputs),
        )

    def start_login(self) -> None:
        self.run_process(
            [
                python_executable(),
                str(self.paths.market_table_update),
                "--login",
                "--headed",
            ],
            action="login", cwd=self.paths.market_table_update_dir,
            status="正在打开登录窗口...",
        )


class GuangdongPricePage(ToolPage):
    tool_id = 'guangdong-price'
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
            title="广东电价预测",
            actions_below_content=True,
        )
        self.paths = paths
        self.file_dialogs = _file_dialog_state(paths)
        current = today or date.today()
        self.run_date = tk.StringVar(master=self, value=current.isoformat())
        self.master_workbook = tk.StringVar(
            master=self,
            value=str(paths.guangdong_price_master_workbook),
        )
        self.prediction_input = self.master_workbook
        self.prediction_output_dir = tk.StringVar(
            master=self, value=str(paths.guangdong_prediction_output_dir)
        )
        self.training_months = tk.StringVar(master=self, value="0")
        self.forecast_days = tk.StringVar(master=self, value="1")

        form = ttk.LabelFrame(self.content, text="1. 补齐历史数据总表", padding=FORM_PADDING)
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="运行日 D").grid(row=0, column=0, sticky="w", pady=3)
        DateInput(form, textvariable=self.run_date, width=16).grid(
            row=0, column=1, sticky="w", pady=3
        )
        master_button = _add_path_row(
            form,
            row=1,
            label="数据总表",
            variable=self.master_workbook,
            command=lambda: self.open_business_directory(self.master_workbook.get(), workbook=True),
            button_text="打开目录", icon=False,
        )

        prediction = ttk.LabelFrame(self.content, text="2. 使用总表预测 D+1 至 D+15", padding=FORM_PADDING)
        prediction.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        prediction.columnconfigure(1, weight=1)
        ttk.Label(prediction, text="建模输入表").grid(row=0, column=0, sticky="w", pady=3)
        input_name = tk.StringVar(self)

        def update_input_name(*_args):
            value = self.prediction_input.get().strip()
            input_name.set(Path(value).name if value else "未设置数据总表")

        self.prediction_input.trace_add("write", update_input_name)
        update_input_name()
        ttk.Label(prediction, textvariable=input_name, justify="left").grid(
            row=0, column=1, columnspan=2, sticky="w", pady=3)
        prediction_dir_button = _add_path_row(
            prediction,
            row=1,
            label="预测输出目录",
            variable=self.prediction_output_dir,
            command=self.choose_prediction_output_dir,
            button_text="选择目录",
        )
        ttk.Label(prediction, text="滚动训练月数（0 为自动）").grid(
            row=3, column=0, sticky="w", pady=3
        )
        self.training_months_entry = ttk.Spinbox(
            prediction, from_=0, to=24, textvariable=self.training_months, width=8
        )
        self.training_months_entry.grid(row=3, column=1, sticky="w", pady=3)
        ttk.Label(prediction, text="预测天数").grid(
            row=5, column=0, sticky="w", pady=3
        )
        self.forecast_days_entry = ttk.Spinbox(
            prediction, from_=1, to=15, textvariable=self.forecast_days, width=8
        )
        self.forecast_days_entry.grid(row=5, column=1, sticky="w", pady=3)
        forecast_scope = tk.StringVar(self)
        forecast_status = ttk.Label(prediction, textvariable=forecast_scope, style="Muted.TLabel")
        forecast_status.grid(row=6, column=0, columnspan=3, sticky="w", pady=3)

        def update_forecast_scope(*_args):
            try:
                run_day = parse_date_input(self.run_date.get())
                days = int(self.forecast_days.get())
                if not 1 <= days <= 15:
                    raise ValueError
            except (ValueError, tk.TclError):
                forecast_status.configure(style="Alert.TLabel")
                forecast_scope.set("选择有效运行日期和 1 至 15 个预测日。")
                return
            start = run_day + timedelta(days=1)
            end = run_day + timedelta(days=days)
            scope = f"D+1  {start}" if days == 1 else f"D+1 至 D+{days}  {start} 至 {end}"
            forecast_status.configure(style="Muted.TLabel")
            forecast_scope.set(scope)

        self.run_date.trace_add("write", update_forecast_scope)
        self.forecast_days.trace_add("write", update_forecast_scope)
        update_forecast_scope()

        self.update_button = ttk.Button(form, text="补齐数据总表", command=self.start_update)
        self.update_button.grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.predict_button = ttk.Button(self.actions, text="运行日前预测", command=self.start_prediction, style="Primary.TButton")
        self.predict_button.pack(side="left")
        ttk.Button(
            self.actions,
            text="打开预测目录",
            command=lambda: self.open_business_directory(self.prediction_output_dir.get()),
        ).pack(side="left", padx=(8, 0))
        self.register_busy_widgets(
            self.update_button,
            self.predict_button,
            master_button,
            prediction_dir_button,
        )
        self.update_button.configure(style="TButton")
        self.append_log("运行预测时先补齐近一年总表，再生成每日 96 点电价。账号可在底部“显示辅助面板”管理。")

    def resolve_business_path(self, text: str) -> Path:
        if not text.strip():
            raise ValueError("路径不能为空")
        path = Path(text.strip()).expanduser()
        if not path.is_absolute():
            path = self.paths.guangdong_price_dir / path
        return path.resolve()

    def open_business_directory(self, text: str, *, workbook: bool = False) -> None:
        try:
            path = self.resolve_business_path(text)
            _open_directory(path.parent if workbook else path)
        except ValueError:
            messagebox.showerror("目录无效", "请输入有效的目录或文件路径。", parent=self)
        except FileNotFoundError:
            messagebox.showerror("目录无效", "目录不存在，请检查路径。", parent=self)
        except PermissionError:
            messagebox.showerror("无法打开目录", "没有访问权限，请检查目录权限。", parent=self)
        except OSError:
            messagebox.showerror("无法打开目录", "请确认目录可访问后重试。", parent=self)

    @staticmethod
    def validate_date_range(start_text: str, end_text: str) -> tuple[date, date]:
        start = parse_date_input(start_text)
        end = parse_date_input(end_text)
        if start > end:
            raise ValueError("开始日期不能晚于结束日期")
        return start, end

    def choose_prediction_output_dir(self) -> None:
        selected = filedialog.askdirectory(
            title="选择预测输出目录",
            initialdir=str(
                self.file_dialogs.initial_directory(
                    "guangdong_prediction_output", self.prediction_output_dir.get()
                )
            ),
            parent=self,
        )
        if selected:
            self.prediction_output_dir.set(selected)
            self.file_dialogs.remember_directory("guangdong_prediction_output", selected)

    def build_prediction_command(
        self,
        input_path: Path,
        output_dir: Path,
        forecast_days: int,
        training_months: int | None = None,
    ) -> list[str]:
        months = training_months if training_months is not None else int(self.training_months.get())
        return commands.prediction(self.paths, input_path, output_dir, forecast_days, months, normalize_date_input(self.run_date.get()))

    def start_update(self) -> None:
        try:
            run_date = normalize_date_input(self.run_date.get())
            master_text = self.master_workbook.get().strip()
            if not master_text:
                raise ValueError("数据总表路径不能为空")
            master_path = self.resolve_business_path(master_text)
            if master_path.suffix.lower() != ".xlsx":
                raise ValueError("数据总表必须是 .xlsx 文件")
        except ValueError as exc:
            messagebox.showerror("参数无效", user_error_text(exc), parent=self)
            return
        self.clear_log()
        self.append_log(f"检查截至 {run_date} 的空缺数据")

        def worker() -> dict[str, object]:
            module = load_module("toolbox_guangdong_data_update", self.paths.guangdong_data_update)
            return module.update_master_workbook(run_date=run_date, master_workbook=master_path)

        def finished(outputs: dict[str, Path]) -> None:
            self.master_workbook.set(str(outputs["master"]))
            for name, path in outputs.items():
                self.append_log(f"{name}：{path}")
            self.show_results("数据总表已就绪，可进入第二步运行预测。", (outputs["master"],))

        self.run_in_thread(
            worker,
            action="update", status="正在抓取并合并广东现货数据...",
            on_success=finished,
        )

    def start_prediction(self) -> None:
        try:
            normalize_date_input(self.run_date.get())
            input_text = self.prediction_input.get().strip()
            output_text = self.prediction_output_dir.get().strip()
            if not input_text or not output_text:
                raise ValueError("数据总表与预测输出目录不能为空")
            input_path = self.resolve_business_path(input_text)
            output_dir = self.resolve_business_path(output_text)
        except (ValueError, tk.TclError) as exc:
            messagebox.showerror("参数无效", user_error_text(exc), parent=self)
            return
        try:
            training_months = int(self.training_months.get())
        except ValueError:
            messagebox.showerror("训练窗口无效", "滚动训练月数须为整数。填 0 自动选择，或填写至少 1 个月。", parent=self)
            self.training_months_entry.focus_set()
            return
        try:
            forecast_days = int(self.forecast_days.get())
        except ValueError:
            messagebox.showerror("预测天数无效", "预测天数须为 1 至 15 的整数。", parent=self)
            self.forecast_days_entry.focus_set()
            return
        if not input_path.is_file():
            messagebox.showerror("文件不存在", "请选择有效的建模输入表。", parent=self)
            return
        if training_months != 0 and training_months < 1:
            messagebox.showerror("训练窗口无效", "填 0 自动选择，或填写至少 1 个月。", parent=self)
            return
        if not 1 <= forecast_days <= 15:
            messagebox.showerror("预测天数无效", "预测天数必须在 1 至 15 之间。", parent=self)
            return
        self.clear_log()
        self.run_process(
            self.build_prediction_command(
                input_path, output_dir, forecast_days, training_months
            ),
            action="predict", cwd=self.paths.guangdong_price_dir,
            status="正在训练并生成日前电价预测...",
            on_success=lambda _code: self.show_results("日前电价预测完成。", (output_dir,)),
        )


class WpsWriterPage(ToolPage):
    tool_id = "wps-writer"
    def __init__(
        self, parent: tk.Misc, paths: ToolPaths, registry: TaskRegistry
    ) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="WPS 写入工具",
            expand_content=True,
        )
        self.paths = paths
        # WpsWriterFrame owns its browser/write lifecycle and its own module log.
        # The generic ToolPage task console is unused here and would show a
        # second, misleading empty log and cancel button.
        self.set_task_console_visible(False)
        self.content.rowconfigure(0, weight=1)
        self.content.columnconfigure(0, weight=1)
        self.actions.grid_remove()
        self._writer_load_after_id: str | None = None
        self._writer_load_queue: queue.Queue = queue.Queue()
        self._navigation_paused = False
        self._writer_load_done = False

        if not self.paths.wps_writer.is_file():
            self._show_load_error(FileNotFoundError(f"找不到写入工具脚本：{self.paths.wps_writer}"))
            return

        self.loading_label = ttk.Label(self.content, text="正在加载 WPS 写入工具…", style="Muted.TLabel")
        self.loading_label.grid(row=0, column=0, sticky="nw", pady=12)
        # Importing openpyxl/Playwright may take hundreds of milliseconds on a
        # cold start. Only import Python code in the worker; all Tk operations,
        # including creating WpsWriterFrame, stay on the main thread.
        result_queue = self._writer_load_queue

        def load_writer() -> None:
            try:
                from wps自动.wps_excel_to_kdocs_gui import WpsWriterFrame
                result_queue.put((WpsWriterFrame, None))
            except Exception as exc:
                result_queue.put((None, exc))

        self._writer_loader = threading.Thread(target=load_writer, name="wps-page-loader", daemon=True)
        # Return to Tk so the shell/loading label can paint before imports start.
        # after_idle alone runs among Tk's own redraw handlers; use a short timer.
        self._writer_load_after_id = self.after(50, self._start_writer_load)

    def _start_writer_load(self) -> None:
        if self._writer_load_after_id is not None:
            self.after_cancel(self._writer_load_after_id)
        self._writer_load_after_id = None
        if self._navigation_paused or self._writer_load_done:
            return
        if self._writer_loader.ident is None:
            self._writer_loader.start()
        self._writer_load_after_id = self.after(20, self._finish_writer_load)

    def on_navigation_hidden(self) -> None:
        self._navigation_paused = True
        if self._writer_load_after_id is not None:
            self.after_cancel(self._writer_load_after_id)
            self._writer_load_after_id = None

    def on_navigation_shown(self) -> None:
        self._navigation_paused = False
        if hasattr(self, "writer_frame") and not self.writer_frame.winfo_manager():
            self.writer_frame.grid()
        if not self._writer_load_done and self._writer_load_after_id is None:
            self._writer_load_after_id = self.after(20, self._start_writer_load)

    def _finish_writer_load(self) -> None:
        if self._writer_load_after_id is not None:
            self.after_cancel(self._writer_load_after_id)
        self._writer_load_after_id = None
        if self._navigation_paused or self._writer_load_done:
            return
        try:
            frame_class, error = self._writer_load_queue.get_nowait()
        except queue.Empty:
            self._writer_load_after_id = self.after(20, self._finish_writer_load)
            return
        self.loading_label.destroy()
        self._writer_load_done = True
        if error is not None:
            self._show_load_error(error)
            return
        try:
            self.writer_frame = frame_class(self.content, task_registry=self.registry)
            self.writer_frame.grid(row=0, column=0, sticky="nsew")
            if self._navigation_paused:
                self.writer_frame.grid_remove()
            # 表体是延迟装配的，请求宽度会变大而当前尺寸不变；不主动让视口
            # 重新测量，页面会一直停在装配前的窄宽度上被横向压缩。
            self.refresh_viewport()
        except Exception as exc:
            self._show_load_error(exc)

    def destroy(self) -> None:
        if self._writer_load_after_id is not None:
            self.after_cancel(self._writer_load_after_id)
            self._writer_load_after_id = None
        super().destroy()

    def _show_load_error(self, error: Exception) -> None:
        self.log_console.append("".join(traceback.format_exception(error)), preview=False)
        message = user_error_text(error, fallback="写入工具加载失败，请查看运行日志。")
        self._writer_load_done = True
        self.actions.grid()
        panel = ttk.LabelFrame(self.content, text="写入工具加载失败", padding=FORM_PADDING)
        panel.grid(row=0, column=0, sticky="nsew")
        panel.columnconfigure(0, weight=1)
        ttk.Label(panel, text=message, style="Alert.TLabel", wraplength=760).grid(
            row=0, column=0, sticky="ew"
        )
        actions = self.actions
        ttk.Button(
            actions,
            text="打开配置目录",
            command=lambda: _open_directory(self.paths.wps_writer_dir),
        ).pack(side="left")
        ttk.Button(
            actions,
            text="打开日志目录",
            command=lambda: _open_directory(self.paths.wps_writer_logs_dir),
        ).pack(side="left", padx=(8, 0))
        self.refresh_viewport()

def page_factories() -> Mapping[str, object]:
    return {
        "导出上网电量": OnlineEnergyPage,
        "风力预测截图": WindForecastPage,
        "出力受限分析": TradeAnalysisPage,
        "500kV断面分析": SectionAnalysisPage,
        "广东运行日报解析上传": DailyPdfParserPage,
        "南方分公司电力市场日报": MarketReportPage,
        "出清结果汇总上传": SummaryUploadPage,
        "早报生成": ReportPage,
        "私有数据批量上传": PrivateBatchUploadPage,
        "上传集团每日数据": GroupUploadPage,
        "市场表更新": MarketTableUpdatePage,
        "现货价格分析表更新": SpotPriceUpdatePage,
        "交易系统信息更新": TransactionInfoUpdatePage,
        "功率调整收益统计表更新": PowerBenefitUpdatePage,
        "广东电价预测": GuangdongPricePage,
        "WPS写入工具": WpsWriterPage,
    }
