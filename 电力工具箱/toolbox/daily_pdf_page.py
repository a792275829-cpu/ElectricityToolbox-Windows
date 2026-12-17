from __future__ import annotations

from .ui.collapsible_summary import ConfigSummaryRow
from .ui.form import FormCard, segmented_row, validate_rows
from .ui.tokens import SP_2, px
from . import commands
from .file_rules import default_output_for_pdf

import tkinter as tk
from datetime import date, datetime
from toolbox_background_read import BackgroundRead
from toolbox_dates import daily_pdf_filename_stamp

from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .file_dialogs import FileDialogState
from .page_support import add_path_chip_row, open_directory
from .runtime import TaskRegistry, ToolPaths, load_module
from .tasks import TaskState
from .widgets import ToolPage


class DailyPdfParserPage(ToolPage):
    tool_id = 'daily-pdf-parser'
    def __init__(
        self,
        parent: tk.Misc,
        paths: ToolPaths,
        registry: TaskRegistry,
    ) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="广东运行日报解析上传",
            actions_below_content=True,
        )
        self.paths = paths
        self.file_dialogs = FileDialogState(paths.file_dialog_settings)
        source = self.file_dialogs.last_file("daily_pdf_input")
        default_output = default_output_for_pdf(Path(source)) if source else ""
        self.pdf_path = tk.StringVar(master=self, value=source)
        self.output_path = tk.StringVar(
            master=self, value=self.file_dialogs.last_file("daily_pdf_output", default_output),
        )
        self.mode = tk.StringVar(master=self, value="both")
        self._date_read = BackgroundRead(self)
        self._generated_output = None
        for variable in (self.pdf_path, self.output_path, self.mode):
            variable.trace_add("write", self._invalidate_date_read)

        settings = FormCard(self.content, text="运行日报与容量数据")
        settings.grid(row=0, column=0, sticky="ew")
        self.mode_hint = tk.StringVar(self)
        modes = segmented_row(settings, row=0, label="执行功能", variable=self.mode, hint=self.mode_hint,
                              choices=(("both", "解析并上传"), ("parse", "仅解析"), ("upload", "仅上传")))
        mode_buttons = modes.buttons
        self.pdf_button = add_path_chip_row(
            settings,
            row=1,
            label="运行日报 PDF",
            variable=self.pdf_path,
            command=self.choose_pdf,
            required=True,
            placeholder="点击选择广东运行日报 PDF…",
        )
        self.output_label = tk.StringVar(master=self, value="输出 Excel")

        def summarize_output():
            prefix = "已有容量 Excel" if self.mode.get() == "upload" else "输出 Excel"
            val = self.output_path.get().strip()
            return f"{prefix}：{Path(val).name if val else '自动命名'}"

        self.output_summary = ConfigSummaryRow(
            self.content,
            summary_fn=summarize_output,
            watch=(self.output_path, self.mode),
            relayout=self.refresh_viewport,
        )
        self.output_summary.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        self.output_button = add_path_chip_row(
            self.output_summary.content,
            row=0,
            label=self.output_label,
            variable=self.output_path,
            command=self.choose_output,
            writable=lambda: self.mode.get() != "upload",
            allow_new=True,
            placeholder="自动按 PDF 命名（点击更改）",
        )
        self.run_button = ttk.Button(self.actions, text="解析并上传", command=self.start_parse)
        self.open_button = ttk.Button(
            self.actions, text="打开输出目录", command=self.open_output_directory
        )
        self.output_button.use_footer_folder()
        self._output_directory = self.output_button.folder_path
        self.place_page_actions(self.run_button, self.open_button)
        self.mode.trace_add("write", self._update_mode)
        self._update_mode()
        self.register_busy_widgets(self.run_button, self.pdf_button, self.output_button, *mode_buttons)

    def _invalidate_date_read(self, *_args) -> None:
        self._date_read.cancel()
        self.ready_summary.set("")

    def _update_mode(self, *_args) -> None:
        mode = self.mode.get()
        self.mode_hint.set({
            "both": "选择源 PDF，自动解析容量 Excel 并上传两份文件。",
            "parse": "选择源 PDF，解析并生成报价容量 Excel。",
            "upload": "选择源 PDF 与已有报价容量 Excel 并上传。",
        }[mode])
        label = {"both": "解析并上传", "parse": "开始解析", "upload": "上传已有文件"}[mode]
        if self._fixed_bar is not None:
            label = f"▷ {label}  Ctrl+↵"
        self.run_button.configure(text=label)
        self.open_button.configure(text="打开文件目录" if mode == "upload" else "打开输出目录")
        self.output_label.set("已有容量 Excel" if mode == "upload" else "输出 Excel")
        if mode == "upload":
            self.output_summary.ensure_expanded()
        self.refresh_viewport()

    def choose_pdf(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择广东运行日报 PDF",
            initialdir=str(
                self.file_dialogs.initial_directory("daily_pdf_input", self.pdf_path.get())
            ),
            filetypes=[("PDF 文件", "*.pdf"), ("所有文件", "*.*")],
            parent=self,
        )
        if selected:
            source = Path(selected)
            self.pdf_path.set(str(source))
            self.output_path.set(str(default_output_for_pdf(source)))
            self.file_dialogs.remember_file("daily_pdf_input", source)
            self.file_dialogs.remember_files("daily_pdf_output", [])

    def choose_output(self) -> None:
        current = self.output_path.get().strip()
        initialdir = str(self.file_dialogs.initial_directory("daily_pdf_output", current))
        filetypes = [("Excel 工作簿", "*.xlsx")]
        if self.mode.get() == "upload":
            selected = filedialog.askopenfilename(
                title="选择已有报价容量 Excel", initialdir=initialdir, filetypes=filetypes, parent=self,
            )
        else:
            selected = filedialog.asksaveasfilename(
                title="保存解析结果",
                initialdir=initialdir,
                initialfile=Path(current).name if current else "现货运行日报报价容量区间.xlsx",
                defaultextension=".xlsx",
                filetypes=filetypes,
                parent=self,
            )
        if selected:
            self.output_path.set(selected)
            self.file_dialogs.remember_file("daily_pdf_output", selected)

    def build_command(
        self,
        pdf_path: Path,
        output_path: Path,
    ) -> list[str]:
        return commands.daily_pdf(self.paths, pdf_path, output_path, self.mode.get())

    def start_parse(self) -> None:
        if self.busy or self._date_read.pending or self._source_task_running():
            return
        if not validate_rows(self.pdf_button, self.output_button):
            return
        source = Path(self.pdf_path.get().strip()).expanduser()
        if source.suffix.lower() != ".pdf":
            self.pdf_button.form_row.reject("请选择有效的 PDF 文件。")
            return

        output_text = self.output_path.get().strip()
        output = Path(output_text).expanduser() if output_text else default_output_for_pdf(source)
        if output.suffix.lower() != ".xlsx":
            output = output.with_suffix(".xlsx")
        self.output_path.set(str(output))
        mode = self.mode.get()
        if mode == "upload" and not output.is_file():
            self.output_button.form_row.reject("仅上传需要选择已生成的报价容量 Excel。")
            return
        if mode != "parse":
            script = self.paths.daily_pdf_parser
            self.ready_summary.set("正在读取 PDF 报告日期…")

            def finished(report_date, error):
                if error:
                    self.ready_summary.set("需修正 · 无法核对报告日期或上传文件")
                    if self._fixed_bar is None or self.winfo_viewable():
                        messagebox.showerror("无法核对报告", error, parent=self)
                else:
                    self.ready_summary.set(f"报告日期 · {report_date}")
                    if self._fixed_bar is None or self.winfo_viewable():
                        self._submit_pdf(source, output, mode, report_date)

            stamp = daily_pdf_filename_stamp(source) if mode == "both" else None
            if stamp:
                try:
                    report_date = date.fromisoformat(stamp)
                except ValueError:
                    finished(None, "PDF 文件名中的报告日期无效，请核对年月日。")
                else:
                    finished(report_date.isoformat(), None)
                return

            def read():
                module = load_module("toolbox_daily_pdf", script)
                if mode == "upload":
                    return module.build_upload_plan(source, output).report_date.isoformat()
                return datetime.strptime(module.extract_report_date(source), "%Y%m%d").date().isoformat()

            self._date_read.start(read, finished)
        else:
            self._submit_pdf(source, output, mode)

    def _submit_pdf(self, source, output, mode, report_date="") -> None:
        existing = mode != "upload" and output.exists()
        if mode != "parse" or existing:
            title = "上传广东运行日报" if mode != "parse" else "覆盖解析结果"
            details = [f"报告日期：{report_date}"] if report_date else []
            if mode != "parse":
                details.append("目标：清能平台 · 按报告日期提交源 PDF 与报价容量 Excel。")
            if existing:
                details.append("会覆盖现有的报价容量 Excel。")
            if not self.confirm_submission(title, "确认提交" if mode != "parse" else "确认覆盖",
                                           details, (source, output)):
                return
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log_console.append(str(exc), preview=False)
            messagebox.showerror("无法创建输出目录", "请检查输出路径和目录写入权限后重试。", parent=self)
            return
        self.clear_log()
        self._generated_output = (output, self._output_stamp(output)) if mode == "both" else None

        def on_success(_code: int) -> None:
            if not output.is_file():
                self.status_var.set("未找到报价容量 Excel")
                summary, advice = "未找到报价容量 Excel", "检查文件和目录后重试。"
                self.log_console.finish("执行失败", summary, advice)
                self._show_failure_result("执行失败", summary)
                return
            title = {"both": "解析并上传完成", "parse": "解析完成", "upload": "上传完成"}[mode]
            detail = "，已核对网站状态" if mode != "parse" else ""
            self.show_results(f"{title}{detail}。", (output,), labels={output: "打开 Excel"})

        self.run_process(
            commands.daily_pdf(self.paths, source, output, mode),
            action='run', cwd=self.paths.daily_pdf_parser_dir,
            request=(self.tool_id, dict(pdf_path=str(source), output_path=str(output), mode=mode)),
            cancellable=mode == "parse",
            status={"both": "正在解析运行日报并上传 PDF、Excel...", "parse": "正在解析运行日报并生成 Excel...", "upload": "正在上传源 PDF 和报价容量 Excel..."}[mode],
            on_success=on_success,
        )

    @staticmethod
    def _output_stamp(path):
        try:
            stat = path.stat()
            return stat.st_size, stat.st_mtime_ns
        except OSError:
            return None

    def _finish_snapshot(self, snapshot, callback) -> None:
        super()._finish_snapshot(snapshot, callback)
        generated, self._generated_output = self._generated_output, None
        if generated and snapshot.state is TaskState.FAILED and (snapshot.replay or {}).get("action") == "run":
            path, before = generated
            now = self._output_stamp(path)
            if now is not None and now != before:
                self.add_result_note("解析 Excel 已保留。请先核对网站记录。", (path,))
                self.registry.record_outputs(snapshot.task_id, (path,))

    def open_output_directory(self) -> None:
        output_text = self.output_path.get().strip()
        output = Path(output_text).expanduser() if output_text else Path.home() / "Downloads"
        open_directory(output.parent if output.suffix else output)
