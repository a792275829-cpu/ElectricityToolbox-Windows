from __future__ import annotations

from .ui.collapsible_summary import ConfigSummaryRow
from .ui.file_list import FileListCard
from .ui.form import FormCard, FormRow, date_row, options_row, readonly_row, validate_rows
from .ui.tokens import CARD_GAP, CARD_PAD, SP_1, SP_2, px, wrap_to_width
from . import commands, file_rules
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

from collections.abc import Mapping
from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from toolbox_storage import data_path, online_energy_filename, prediction_filename, report_filename
from toolbox_dates import MARKET_DAY_AHEAD_LAG, MARKET_REALTIME_LAG, MARKET_SETTLEMENT_LAG
from toolbox_workbook_defaults import annual_workbook
from toolbox_trade_batch import plan_batch_outputs, run_toolbox_batch
from .file_dialogs import FileDialogState
from .runtime import (
    TaskRegistry,
    ToolPaths,
    load_module,
    python_executable,
    utf8_environment,
)
from .widgets import ToolPage
from .workbook_ui import WorkbookUpdatePage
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
from .page_support import DATE_INPUT_ERROR, add_date_row, normalize_date_input, parse_date_input
from .page_support import (
    add_path_chip_row as _add_path_chip_row,
    add_path_row as _add_path_row,
    clearing_file_date,
    confirm_clear_files,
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

        form = FormCard(self.content, text="导出设置")
        form.grid(row=0, column=0, sticky="ew")
        self.date_hint = tk.StringVar(self, "点击日期框弹出双月日历，或直接输入 YYYY-MM-DD。")
        dates = add_date_row(form, row=0, label="导出日期",
                             start_variable=self.start_date, end_variable=self.end_date, hint=self.date_hint)
        self.date_inputs = dates
        self.output_location = tk.StringVar(self, value=str(self.paths.online_energy_output_dir))
        for variable in (self.start_date, self.end_date):
            variable.trace_add("write", self._update_export_hint)
        self._update_export_hint()

        actions = self.actions
        self.export_button = ttk.Button(
            actions, text="开始导出", command=self.start_export
        )
        output_button = ttk.Button(
            actions,
            text="打开输出目录",
            command=lambda: _open_directory(self.paths.online_energy_output_dir),
        )
        self._output_directory = lambda: self.paths.online_energy_output_dir
        self.place_page_actions(self.export_button, output_button)
        self.register_busy_widgets(self.export_button, dates.start_entry, dates.end_entry)

    def _update_export_hint(self, *_args) -> None:
        start, end = self.date_inputs.selected_dates()
        if start is None or end is None or start > end:
            self.date_hint.set("点击日期框弹出双月日历，或直接输入 YYYY-MM-DD。")
            self.ready_summary.set("请核对导出日期")
            return
        self.date_hint.set("点击日期框弹出双月日历，或直接输入 YYYY-MM-DD。")
        self.ready_summary.set("")

    def build_export_command(self, start_date: str, end_date: str) -> list[str]:
        return commands.dated_range_script(self.paths.online_energy, start_date, end_date)

    def start_export(self) -> None:
        if self.busy or self._source_task_running():
            return
        if not validate_rows(self.date_inputs):
            return
        start_date = normalize_date_input(self.start_date.get())
        end_date = normalize_date_input(self.end_date.get())
        targets = []
        output_dir = self.paths.online_energy_output_dir
        start_file, end_file = online_energy_filename(start_date), online_energy_filename(end_date)
        try:
            targets = sorted(path for path in output_dir.glob("上网电量汇总_????-??-??.xlsx")
                             if start_file <= path.name <= end_file)
        except OSError as exc:
            messagebox.showerror("无法检查输出目录", user_error_text(exc), parent=self)
            return
        if targets and not self.confirm_submission(
            "覆盖已有上网电量导出", "确认覆盖并导出", (f"导出日期  {start_date} 至 {end_date}",), targets,
        ):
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
            request=(self.tool_id, dict(start_date=start_date, end_date=end_date)),
            status=status,
            structured=True, on_success=self._export_finished,
        )

    def _export_finished(self, result: TaskOutput) -> None:
        files = result.outputs
        self.show_results("上网电量导出完成。", files)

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

        self.file_card = FileListCard(
            self.content,
            text="待分析文件",
            add=self.add_files,
            changed=self._save_selected_files,
            auxiliary=("自动匹配 D 和 D-2", self.auto_match_files),
            empty_prompt="点击添加出清 Excel 文件",
        )
        self.file_card.grid(row=0, column=0, sticky="ew")
        self.set_files(self.file_dialogs.last_files("trade_analysis_input"))

        self.output_summary = ConfigSummaryRow(
            self.content,
            summary_fn=lambda: f"输出至 {Path(self.output_dir.get().strip() or 'Downloads').name}",
            watch=(self.output_dir,),
            relayout=self.refresh_viewport,
        )
        self.output_summary.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        self.output_picker = _add_path_chip_row(
            self.output_summary.content,
            row=0,
            label="输出目录",
            variable=self.output_dir,
            command=self.choose_output_dir,
            kind="dir", writable=True, allow_new=True,
        )

        self.run_button = ttk.Button(self.actions, text="开始分析", command=self.start_analysis)
        self._output_directory = self.output_picker.folder_path
        self.output_picker.use_footer_folder()
        output_button = ttk.Button(self.actions, text="打开输出目录", command=self.output_picker.open_folder)
        self.place_page_actions(self.run_button, output_button)
        self.register_busy_widgets(self.run_button, self.output_picker)

    @staticmethod
    def find_clearing_files_for_dates(
        today: date,
        downloads_dir: Path | None = None,
    ) -> list[Path]:
        return file_rules.find_clearing_files_for_dates(today, downloads_dir)

    def set_files(self, paths: list[Path]) -> None:
        self._reset_retry_label()
        self.files = list(paths)
        self.file_card.set_paths(self.files)

    def _save_selected_files(self, paths):
        self.set_files(paths)
        self.file_dialogs.remember_files("trade_analysis_input", self.files)

    def set_busy(self, busy: bool, status: str = "") -> None:
        super().set_busy(busy, status)
        self.file_card.set_busy(busy)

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
        self.append_log("自动匹配文件：")
        for label, day in (("D", today), ("D-2", today - timedelta(days=2))):
            self.append_log(f"{label}（{day:%Y-%m-%d}）  {by_date.get(day, '未匹配')}")
        for path in matches:
            self.append_log(str(path))

    def add_files(self) -> None:
        selected = filedialog.askopenfilenames(
            title="选择出清 Excel 文件",
            initialdir=str(self.file_dialogs.initial_directory("trade_analysis_input")),
            filetypes=[("Excel 文件", "*.xlsx"), ("所有文件", "*.*")],
            parent=self,
        )
        if not selected:
            return
        paths = {path.resolve(): path for path in self.files}
        for item in selected:
            path = Path(item)
            paths.setdefault(path.resolve(), path)
        self._save_selected_files(list(paths.values()))

    def remove_selected(self) -> None:
        self.file_card.remove_selected()

    def clear_files(self) -> None:
        if not self.busy and confirm_clear_files(self, len(self.files)):
            self._save_selected_files([])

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
        if self.busy or self._source_task_running():
            return
        if not self.files:
            messagebox.showwarning(
                "缺少文件", "请先添加至少一个 Excel 文件。", parent=self
            )
            return
        if not validate_rows(self.output_picker):
            return
        output_dir = Path(self.output_dir.get().strip())
        selected_files = list(self.files)
        try:
            planned = plan_batch_outputs(selected_files, output_dir)
        except ValueError as exc:
            messagebox.showerror("输出文件冲突", user_error_text(exc), parent=self)
            return
        existing = tuple(output for _, output in planned if output.exists())
        if existing and not self.confirm_submission(
            "覆盖分析报告", "确认覆盖并分析", (f"本次分析 {len(selected_files)} 份 Excel。",), existing,
        ):
            return
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("无法创建输出目录", user_error_text(exc, fallback="请检查输出路径和访问权限。"), parent=self)
            return
        self.clear_log()

        def worker() -> TaskOutput:
            module = load_module("toolbox_trade_analysis", self.paths.trade_analysis)
            return run_toolbox_batch(selected_files, output_dir, module.generate_report, self.append_log)

        self.run_in_thread(
            worker,
            action="run", status="正在生成分析报告...",
            on_success=lambda result: self.show_results("分析报告生成完成。", result.outputs),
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

        form = FormCard(self.content, text="报告日期与数据源")
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        self.report_date_input = date_row(form, row=0, label="报告日期", variable=self.report_date, width=18)
        auto_button = ttk.Button(form, text="自动匹配 Excel", command=self.auto_fill, style="SummaryLink.TButton")
        auto_button.grid(row=0, column=2, sticky="w", padx=(px(self, SP_2), 0))
        self.source_hints = [tk.StringVar(self) for _ in range(3)]
        source_chips = [
            _add_path_chip_row(
                form,
                row=1,
                label="报告日（日前）",
                variable=self.day_ahead_workbook,
                command=lambda: self.choose_excel(self.day_ahead_workbook, "report_day_ahead"),
                required=True, hint=self.source_hints[0], placeholder="点击选择日前电量/价格 Excel…",
            ),
            _add_path_chip_row(
                form,
                row=2,
                label="前一日（上网）",
                variable=self.online_workbook,
                command=lambda: self.choose_excel(self.online_workbook, "report_online"),
                required=True, hint=self.source_hints[1], placeholder="点击选择上网电量 Excel…",
            ),
            _add_path_chip_row(
                form,
                row=3,
                label="前两日（日清）",
                variable=self.daily_workbook,
                command=lambda: self.choose_excel(self.daily_workbook, "report_daily"),
                required=True, hint=self.source_hints[2], placeholder="点击选择日清数据 Excel…",
            ),
        ]

        def summarize_report_options():
            steps = []
            if self.fetch_data.get():
                steps.append("抓取汇总")
            if self.generate_word.get():
                steps.append("生成 Word")
            tmpl = Path(self.template_report.get().strip()).name if self.template_report.get().strip() else "默认模板"
            return f"{' + '.join(steps) or '未选择步骤'} · {tmpl}"

        self.options_summary = ConfigSummaryRow(
            self.content,
            summary_fn=summarize_report_options,
            watch=(self.fetch_data, self.generate_word, self.template_report),
            relayout=self.refresh_viewport,
        )
        self.options_summary.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        checks = options_row(self.options_summary.content, row=0, label="执行内容", options=(
            ("抓取网站数据并汇总 Excel", self.fetch_data), ("生成 Word 报告", self.generate_word),
        ))
        template_chip = _add_path_chip_row(
            self.options_summary.content,
            row=1,
            label="Word 模板",
            variable=self.template_report,
            command=self.choose_template,
            placeholder="默认模板（可选）",
        )
        browse_buttons = [*source_chips, template_chip]

        self.source_day_labels = [tk.StringVar(self) for _ in range(3)]
        self.source_status = [tk.StringVar(self) for _ in range(3)]
        for hint, day, state in zip(self.source_hints, self.source_day_labels, self.source_status):
            def show_hint(*_args, target=hint, date_label=day, status=state):
                day_text = f"目标日期 {date_label.get()}" if date_label.get() else ""
                target.set(" · ".join(filter(None, (day_text, status.get()))))
            day.trace_add("write", show_hint)
            state.trace_add("write", show_hint)
        self.report_sources = browse_buttons
        self.source_entries = {field: chip for field, chip in zip(
            ("day_ahead_workbook", "online_workbook", "daily_workbook"), source_chips)}
        self._source_chips = source_chips

        actions = self.actions
        self.run_button = ttk.Button(actions, text="开始生成", command=self.start_report)
        output_button = ttk.Button(
            actions,
            text="打开输出目录",
            command=lambda: _open_directory(data_path(self.paths.report_root / "输出")),
        )
        self._output_directory = lambda: data_path(self.paths.report_root / "输出")
        self.place_page_actions(self.run_button, output_button)
        self.auto_match_button = auto_button
        for variable in (self.report_date, self.generate_word, self.day_ahead_workbook,
                         self.online_workbook, self.daily_workbook):
            variable.trace_add("write", self._refresh_sources)
        self._refresh_sources()
        self.register_busy_widgets(self.run_button, auto_button, *checks, *browse_buttons)

    def _refresh_sources(self, *_args) -> None:
        show_word = bool(self.generate_word.get())
        for chip in self._source_chips:
            chip.form_row.set_visible(show_word)
        if not show_word:
            self.auto_match_button.grid_remove()
            self.refresh_viewport()
            return

        self.auto_match_button.grid()
        try:
            previous_day, report_day, daily_day = self.source_dates(self.report_date.get().strip())
            dates = [value.isoformat() for value in (report_day, previous_day, daily_day)]
        except (ValueError, OverflowError):
            dates = [""] * len(self.source_day_labels)
        sources = self.day_ahead_workbook, self.online_workbook, self.daily_workbook
        for label, value, status, source in zip(self.source_day_labels, dates, self.source_status, sources):
            label.set(value)
            path = source.get().strip()
            day = clearing_file_date(Path(path)) if path else None
            status.set("未找到文件" if not path or not Path(path).is_file()
                       else "日期冲突" if day and day.isoformat() != value else "文件已就绪")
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
        for target_day, index in zip(target_dates, (1, 0, 2)):
            self.source_status[index].set("未匹配 · 请手选" if target_day.isoformat() in missing else "已匹配")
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
        if self.busy or self._source_task_running():
            return
        active_inputs = self.report_sources if self.generate_word.get() else []
        if not validate_rows(self.report_date_input, *active_inputs):
            return
        report_date = normalize_date_input(self.report_date.get())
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
            fields = ("online_workbook", "day_ahead_workbook", "daily_workbook")
            labels = ("D-1 上网电量", "D 日前电量与价格", "D-2 日清数据")
            source_paths = []
            for field, label, day in zip(fields, labels, self.source_dates(report_date)):
                text = getattr(self, field).get().strip()
                source = Path(text).expanduser()
                if not text or not source.is_file():
                    self.source_entries[field].focus_set()
                    messagebox.showerror("请核对数据源", f"{label} · 需要日期 {day} 的 Excel。", parent=self)
                    return
                source_paths.append(source)
            missing = []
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
        output_dir = data_path(self.paths.report_root / "输出")
        existing = list(output_dir.glob(f"每日数据汇总_*_{report_date}_vs_????-??-??.xlsx")) if self.fetch_data.get() else []
        if self.generate_word.get():
            existing.extend(path for path in (output_dir / report_filename(report_date),
                                               output_dir / f"red_report_audit_{report_date}.json") if path.exists())
        if existing and not self.confirm_submission("覆盖已有早报结果", "确认覆盖并生成",
                                                    (f"报告日期  {report_date}",), existing):
            return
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
            on_success=self._show_report_results,
        )

    def _show_report_results(self, result: TaskOutput) -> None:
        words = [p for p in result.outputs if p.suffix.lower() == ".docx"]
        sheets = [p for p in result.outputs if p.suffix.lower() == ".xlsx"]
        labels = {}
        if len(words) == 1:
            labels[words[0]] = "打开 Word"
        if len(sheets) == 1:
            labels[sheets[0]] = "打开 Excel"
        self.show_results("早报生成完成", result.outputs,
                          primary=words[0] if len(words) == 1 else None, labels=labels)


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
            master=self, value="请选择能销数据"
        )
        self.force = tk.BooleanVar(master=self, value=False)

        panel = FormCard(self.content, text="待上传文件")
        panel.grid(row=0, column=0, sticky="ew")
        self.file_name = tk.StringVar(self, value="")
        file_hint = tk.StringVar(self)

        def update_file_hint(*_args):
            file_hint.set(f"{self.summary_var.get()} · 省内数据由内置模板自动生成。")

        self.summary_var.trace_add("write", update_file_hint)
        update_file_hint()
        self.choose_button = _add_path_chip_row(
            panel, row=0, label="能销数据", variable=self.file_name, command=self.choose_files,
            hint=file_hint, placeholder="点击选择能销数据 Excel…",
        )
        self.options_summary = ConfigSummaryRow(
            self.content,
            summary_fn=lambda: ("⚠ 覆盖已上传同日数据 · 省内按模板自动生成"
                                if self.force.get() else "跳过已上传数据 · 省内按模板自动生成"),
            watch=(self.force,),
            warning_fn=lambda: bool(self.force.get()),
            relayout=self.refresh_viewport,
        )
        self.options_summary.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        risk = tk.StringVar(self)
        def update_risk(*_args):
            risk.set("将覆盖目标平台已上传的同日数据，请先核对目标日期。" if self.force.get() else "")
        self.force.trace_add("write", update_risk)
        overwrite, = options_row(self.options_summary.content, row=0, label="上传选项",
                                 options=(("已上传数据也覆盖", self.force),), hint=risk)
        self.upload_button = ttk.Button(self.actions, text="开始上传", command=self.confirm_upload)
        self.place_page_actions(self.upload_button)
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
        self.file_name.set(str(paths[0]) if paths else "")
        self.selection_var.set("\n".join(path.name for path in paths))
        reason = user_error_text(error, fallback="无法读取文件，请确认文件可访问后重试。")
        self.summary_var.set(f"文件校验失败：{reason}")

    def _show_validated_files(self, target_date, uploads):
        self.selected_paths = [item.path for item in uploads if item.kind == "能销"]
        self.file_name.set(str(self.selected_paths[0]) if self.selected_paths else "")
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
        if self.busy or self._source_task_running():
            return
        if not self.selected_paths:
            messagebox.showwarning("缺少文件", "请先选择上传文件。", parent=self)
            return
        selected_paths = list(self.selected_paths)
        force = self.force.get()
        if not self.confirm_submission(
            "上传集团每日数据", "确认上传并建报",
            (self.summary_var.get(), "目标：集团每日数据系统。省内数据由内置模板生成。",
             "按业务日期上传并在需要时新建日报。",
             "将重新导入已上传的数据。" if force else "已上传的数据将在查询后跳过。"),
            selected_paths, risk_level="warning" if force else "info",
        ):
            return
        self.clear_log()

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
            cancellable=False, request=(self.tool_id, dict(files=[str(path) for path in selected_paths], force=force)),
            on_success=lambda _result: self.show_results("集团每日数据处理完成，上传与跳过明细见运行日志。"),
        )

    def start_login(self) -> None:
        self.run_process(
            [python_executable(), str(self.paths.group_upload), "--login"],
            action="login", cwd=self.paths.group_upload_dir,
            status="正在打开登录窗口...",
        )


class MarketTableUpdatePage(WorkbookUpdatePage):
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

        self.build_update_form("基准日期范围")
        self.add_workbook_target()
        self.mapping_lines = tuple(f"{index}. {text}" for index, text in enumerate(self.MAPPING_DESCRIPTIONS, 1))
        self.date_inputs = self.dates

        sources = ttk.Frame(self.content, style="Workspace.TFrame")
        sources.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        source_header = ttk.Frame(sources, style="Workspace.TFrame")
        source_header.pack(fill="x")
        ttk.Label(source_header, text="数据来源日期", style="FormLabel.TLabel").pack(side="left")
        self.source_year = tk.StringVar(self)
        ttk.Label(source_header, textvariable=self.source_year, style="FormSubtle.TLabel").pack(side="right")
        self.source_hint = tk.StringVar(self)
        self.source_cells = ttk.Frame(sources, style="Workspace.TFrame")
        self.source_cells.pack(fill="x", pady=px(self, SP_1))
        self.source_cells.bind("<Configure>", self._layout_source_dates)
        source_hint_label = ttk.Label(sources, textvariable=self.source_hint, style="FormSubtle.TLabel", justify="left")
        source_hint_label.pack(fill="x")
        wrap_to_width(source_hint_label, sources)
        self.source_dates = []
        for offset, label in (
            (0, "日前负荷、运行数据"),
            (MARKET_DAY_AHEAD_LAG, "日前市场、运行方式"),
            (MARKET_REALTIME_LAG, "实际负荷、实时市场"),
            (MARKET_SETTLEMENT_LAG, "发电侧与用电侧结算"),
        ):
            cell = ttk.Frame(self.source_cells, style="Workspace.TFrame")
            ttk.Label(cell, text="D" if not offset else f"D-{offset}",
                      style="FormSubtle.TLabel").pack(anchor="w")
            ttk.Separator(cell).pack(fill="x", pady=(3, 2))
            day = ttk.Label(cell, style="DateSource.TLabel")
            day.pack(anchor="w")
            ttk.Label(cell, text=label, style="FormSubtle.TLabel").pack(anchor="w")
            self.source_dates.append((offset, cell, day))

        self.add_write_options(rules_text="\n".join(self.mapping_lines))
        self.options_summary.grid(row=2, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        self.mapping_copy = ttk.Button(
            self.options_summary.content,
            text="复制更新口径",
            style="SummaryLink.TButton",
            command=self._copy_mapping,
        )
        self.mapping_copy.grid(row=2, column=1, sticky="w", pady=(px(self, SP_1), 0))

        self.add_update_actions(preview=True)
        for variable in (self.start_date, self.end_date, self.workbook, self.overwrite):
            variable.trace_add("write", self._refresh_market_scope)
        self._market_columns = 0
        self._layout_source_dates()
        self._refresh_market_scope()

    def _copy_mapping(self):
        self.clipboard_clear()
        self.clipboard_append("\n".join(self.mapping_lines))

    def _layout_source_dates(self, _event=None) -> None:
        available = self.source_cells.winfo_width()
        required = max(cell.winfo_reqwidth() for _, cell, _ in self.source_dates) * 4 + 32
        columns = 4 if available >= required else 2
        if columns == self._market_columns:
            return
        self._market_columns = columns
        for index in range(4):
            self.source_cells.columnconfigure(index, weight=int(index < columns), uniform="source")
        for index, (_, cell, _) in enumerate(self.source_dates):
            cell.grid(row=index // columns, column=index % columns, sticky="ew", padx=(0, 8), pady=5)

    def _refresh_market_scope(self, *_args) -> None:
        start, end = self.date_inputs.selected_dates()
        problem = ("请输入有效的开始日期。" if start is None else
                   "请输入有效的结束日期。" if end is None else
                   "结束日期早于开始日期，请重新选择。" if start > end else
                   "起始日期过早，无法计算来源日期。" if start.toordinal() <= MARKET_SETTLEMENT_LAG else "")
        if problem:
            for _, cell, _ in self.source_dates:
                cell.grid_remove()
            self._market_columns = 0
            self.source_hint.set(problem)
            self.source_year.set("")
            self.ready_summary.set("需修正 · 请核对基准日期")
        else:
            cross_year = start.year != (start - timedelta(days=MARKET_SETTLEMENT_LAG)).year
            for offset, _, label in self.source_dates:
                source_day = start - timedelta(days=offset)
                label.configure(text=source_day.isoformat() if cross_year else source_day.strftime("%m / %d"),
                                style="DateSourceYear.TLabel" if cross_year else "DateSource.TLabel")
            self._layout_source_dates()
            self.source_hint.set("按起始日示例，区间内逐日顺延" if start != end else "")
            self.source_year.set("" if cross_year else f"{start.year} 年")
            name = Path(self.workbook.get().strip()).name
            self.ready_summary.set("" if name else "请选择市场 Excel")
        for button in (self.update_button, self.preview_button):
            button.state(["disabled" if problem or self.busy else "!disabled"])

    def set_busy(self, busy: bool, status: str = "") -> None:
        super().set_busy(busy, status)
        self._refresh_market_scope()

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
        if self.busy or self._source_task_running() or not validate_rows(self.dates, self.workbook_button):
            return
        start_date, end_date = parse_date_input(self.start_date.get()), parse_date_input(self.end_date.get())
        workbook = Path(self.workbook.get().strip()).expanduser()
        overwrite, backup = self.overwrite.get(), self.create_backup.get()
        command = self.build_update_command(start_date, workbook, end_date=end_date, dry_run=dry_run)
        revision = self._preview_revision
        if not dry_run and not self.confirm_workbook_write(
            (workbook,), f"{start_date} 至 {end_date}", overwrite=overwrite, backup=backup,
        ):
            return
        self.clear_log()
        self.run_process(
            command,
            action="preview" if dry_run else "run", cwd=self.paths.market_table_update_dir,
            status="正在预览市场表变更..." if dry_run else "正在更新市场表...",
            structured=True,
            request=(self.tool_id, dict(start_date=start_date.isoformat(), end_date=end_date.isoformat(),
                                       workbook=str(workbook), overwrite=overwrite, create_backup=backup)),
            on_success=(lambda _: self.show_workbook_preview(
                (workbook,), f"{start_date} 至 {end_date}", revision)) if dry_run
            else (lambda result: self.show_results("市场表更新任务已完成。", result.outputs)),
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
        self.historical_only = tk.BooleanVar(master=self, value=False)

        form = FormCard(self.content, text="预测参数")
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        self.run_date_input = date_row(form, row=0, label="运行日 D", variable=self.run_date)

        def integer_input(parent_frame, row, label, variable, choices, valid, error, hint=""):
            form_row = FormRow(parent_frame, row, label, required=True, hint=hint)
            field = ttk.Spinbox(form_row.body, from_=choices[0], to=choices[1], textvariable=variable, width=8)
            field.grid(row=0, column=0, sticky="w")
            field.form_row = form_row

            def validate():
                try:
                    if valid(int(variable.get())):
                        return None, None
                except ValueError:
                    pass
                return field, error

            form_row.bind_fields((field,), (variable,), validate)
            return field

        forecast_scope = tk.StringVar(self)
        self.forecast_days_entry = integer_input(form, 1, "预测天数", self.forecast_days, (1, 15),
                                                 lambda days: 1 <= days <= 15, "预测天数须为 1 至 15 的整数。",
                                                 hint=forecast_scope)
        ttk.Checkbutton(form, text="仅用历史供需", variable=self.historical_only).grid(row=2, column=0, sticky="w")

        def summarize_gd_config():
            master_name = Path(self.master_workbook.get().strip() or "数据总表").name
            months = self.training_months.get().strip()
            train_text = "滚动训练 自动" if months in ("", "0") else f"滚动训练 {months} 月"
            out_name = Path(self.prediction_output_dir.get().strip() or "输出目录").name
            return f"{master_name} · {train_text} · 输出至 {out_name}"

        self.config_summary = ConfigSummaryRow(
            self.content,
            summary_fn=summarize_gd_config,
            watch=(self.master_workbook, self.training_months, self.prediction_output_dir),
            relayout=self.refresh_viewport,
        )
        self.config_summary.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        self.master_picker = _add_path_chip_row(
            self.config_summary.content,
            row=0,
            label="数据总表",
            variable=self.master_workbook,
            command=lambda: self.open_business_directory(self.master_workbook.get(), workbook=True),
            required=True, allow_new=True, resolve=self.resolve_business_path,
        )
        self.prediction_picker = _add_path_chip_row(
            self.config_summary.content,
            row=1,
            label="预测输出目录",
            variable=self.prediction_output_dir,
            command=self.choose_prediction_output_dir,
            kind="dir", required=True, writable=True, allow_new=True,
            resolve=self.resolve_business_path,
        )
        self.training_months_entry = integer_input(
            self.config_summary.content, 2, "滚动训练月数", self.training_months, (0, 24),
            lambda months: months >= 0, "填 0 自动选择，或填写至少 1 个月的整数。",
            hint="0 为自动选择训练窗口",
        )

        def update_forecast_scope(*_args):
            try:
                run_day = parse_date_input(self.run_date.get())
                days = int(self.forecast_days.get())
                if not 1 <= days <= 15:
                    raise ValueError
            except (ValueError, tk.TclError):
                forecast_scope.set("选择有效运行日期和 1 至 15 个预测日。")
                return
            start = run_day + timedelta(days=1)
            end = run_day + timedelta(days=days)
            scope = f"D+1  {start}" if days == 1 else f"D+1 至 D+{days}  {start} 至 {end}"
            forecast_scope.set(scope)

        self.run_date.trace_add("write", update_forecast_scope)
        self.forecast_days.trace_add("write", update_forecast_scope)
        update_forecast_scope()

        self.update_button = ttk.Button(self.actions, text="补齐数据总表", command=self.start_update)
        self.predict_button = ttk.Button(self.actions, text="运行日前预测", command=self.start_prediction)
        self.master_picker.use_folder_as_action()
        self.prediction_picker.use_footer_folder()
        self._output_directory = self.prediction_picker.folder_path
        output_button = ttk.Button(self.actions, text="打开输出目录",
                                   command=lambda: self.open_business_directory(self.prediction_output_dir.get()))
        self.place_page_actions(self.predict_button, output_button, self.update_button)
        self.register_busy_widgets(
            self.update_button,
            self.predict_button,
            self.master_picker, self.prediction_picker, self.training_months_entry, self.forecast_days_entry,
        )
        self.ready_summary.set("")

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
        return commands.prediction(self.paths, input_path, output_dir, forecast_days, months,
                                   normalize_date_input(self.run_date.get()), historical_only=self.historical_only.get())

    def start_update(self) -> None:
        if self.busy or self._source_task_running():
            return
        if not validate_rows(self.run_date_input, self.master_picker):
            return
        run_date = normalize_date_input(self.run_date.get())
        master_path = self.resolve_business_path(self.master_workbook.get())
        if master_path.suffix.lower() != ".xlsx":
            self.master_picker.form_row.reject("数据总表必须是 .xlsx 文件。")
            return
        if master_path.exists() and not self.confirm_submission(
            "补齐已有数据总表", "确认更新总表",
            (f"基准日期  {run_date}", "合并总表缺失数据，写入前生成备份。"), (master_path,),
        ):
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
            request=(self.tool_id, dict(run_date=run_date, master_workbook=str(master_path))),
            on_success=finished,
        )

    def start_prediction(self) -> None:
        if self.busy or self._source_task_running():
            return
        if not validate_rows(self.run_date_input, self.master_picker, self.prediction_picker,
                             self.training_months_entry, self.forecast_days_entry):
            return
        run_date = normalize_date_input(self.run_date.get())
        input_path = self.resolve_business_path(self.prediction_input.get())
        output_dir = self.resolve_business_path(self.prediction_output_dir.get())
        training_months = int(self.training_months.get())
        forecast_days = int(self.forecast_days.get())
        if not input_path.is_file():
            self.master_picker.form_row.reject("请选择有效的建模输入表。")
            return
        filename = prediction_filename(forecast_days)
        outputs = (output_dir / filename, output_dir / "MAE.json")
        existing = tuple(path for path in outputs if path.exists())
        command = self.build_prediction_command(input_path, output_dir, forecast_days, training_months)
        if existing and not self.confirm_submission(
            "覆盖预测结果", "确认覆盖并预测",
            (f"基准日期  {run_date}", f"预测范围  D+1 至 D+{forecast_days}"), existing,
        ):
            return
        self.clear_log()
        self.run_process(
            command,
            action="predict", cwd=self.paths.guangdong_price_dir,
            request=(self.tool_id, dict(run_date=run_date, master_workbook=str(input_path),
                                       prediction_output_dir=str(output_dir), forecast_days=forecast_days,
                                       training_months=training_months, historical_only=self.historical_only.get())),
            status="正在训练并生成日前电价预测...",
            on_success=lambda _code: self.show_results(
                "日前电价预测完成。", tuple(p for p in outputs if p.is_file()),
                primary=outputs[0], labels={outputs[0]: "打开预测表", outputs[1]: "打开误差指标"},
            ),
        )


class WpsWriterPage(ToolPage):
    tool_id = "wps-writer"

    def confirm_close(self) -> bool:
        frame = getattr(self, "writer_frame", None)
        if frame is None or not frame.write_in_progress():
            return True
        messagebox.showwarning("WPS 正在写入", "请等待保存与回读完成后再关闭窗口。", parent=self)
        return False

    def __init__(
        self, parent: tk.Misc, paths: ToolPaths, registry: TaskRegistry
    ) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="WPS 写入工具",
            expand_content=True,
            fixed_actions=False,
        )
        self.paths = paths
        # WpsWriterFrame owns its browser/write lifecycle and its own module log.
        # The generic ToolPage task console is unused here and would show a
        # second, misleading empty log and cancel button.
        self.set_task_console_visible(False)
        self.content.fixed_execution_parent = getattr(parent, "fixed_actions_parent", None)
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
        panel = FormCard(self.content, text="写入工具加载失败")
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
