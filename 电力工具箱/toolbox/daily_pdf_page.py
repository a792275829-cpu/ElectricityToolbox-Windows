from __future__ import annotations

from . import commands
from .file_rules import default_output_for_pdf

import tkinter as tk
from toolbox_ui_palette import FORM_PADDING
from toolbox_choices import SegmentedGroup

from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .file_dialogs import FileDialogState
from .page_support import add_path_row, open_directory
from .runtime import TaskRegistry, ToolPaths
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

        settings = ttk.LabelFrame(self.content, text="运行日报与容量数据", padding=FORM_PADDING)
        settings.grid(row=0, column=0, sticky="ew")
        ttk.Label(settings, text="执行功能").grid(row=0, column=0, sticky="w", pady=8)
        modes = SegmentedGroup(settings, variable=self.mode, choices=(("both", "解析并上传"), ("parse", "仅解析"), ("upload", "仅上传")))
        modes.grid(row=0, column=1, columnspan=2, sticky="w")
        mode_buttons = modes.buttons
        pdf_button = add_path_row(
            settings,
            row=1,
            label="运行日报 PDF",
            variable=self.pdf_path,
            command=self.choose_pdf,
            button_text="选择 PDF",
            entry_width=12,
        )
        self.output_label = tk.StringVar(master=self)
        self.output_button = add_path_row(
            settings,
            row=2,
            label=self.output_label,
            variable=self.output_path,
            command=self.choose_output,
            button_text="选择位置",
            entry_width=12,
        )
        self.run_button = ttk.Button(self.actions, text="解析并上传", command=self.start_parse)
        self.run_button.pack(side="left")
        self.open_button = ttk.Button(
            self.actions, text="打开输出目录", command=self.open_output_directory
        )
        self.open_button.pack(side="left", padx=(8, 0))
        self.mode.trace_add("write", self._update_mode)
        self._update_mode()
        self.register_busy_widgets(self.run_button, pdf_button, self.output_button, *mode_buttons)

    def _update_mode(self, *_args) -> None:
        mode = self.mode.get()
        self.run_button.configure(text={"both": "解析并上传", "parse": "开始解析", "upload": "上传已有文件"}[mode])
        self.output_label.set("已有容量 Excel" if mode == "upload" else "输出 Excel")
        self.output_button.configure(text="选择已有 Excel" if mode == "upload" else "选择保存位置")
        self.open_button.configure(text="打开文件目录" if mode == "upload" else "打开输出目录")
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
        source = Path(self.pdf_path.get().strip()).expanduser()
        if not source.is_file() or source.suffix.lower() != ".pdf":
            messagebox.showerror("文件无效", "请选择有效的 PDF 文件。", parent=self)
            return

        output_text = self.output_path.get().strip()
        output = Path(output_text).expanduser() if output_text else default_output_for_pdf(source)
        if output.suffix.lower() != ".xlsx":
            output = output.with_suffix(".xlsx")
        self.output_path.set(str(output))
        mode = self.mode.get()
        if mode == "upload" and not output.is_file():
            messagebox.showerror("文件无效", "仅上传需要选择已生成的报价容量 Excel。", parent=self)
            return
        if mode != "upload" and output.exists() and not messagebox.askyesno(
            "确认覆盖",
            f"输出文件已存在：\n{output}\n\n是否覆盖？",
            parent=self,
        ):
            return

        if mode != "parse" and not messagebox.askyesno(
            "确认上传运行日报",
            f"源 PDF  {source.name}\n报价容量 Excel  {output.name}\n\n按 PDF 报告日期上传到网站。继续？",
            icon=messagebox.WARNING, default=messagebox.NO, parent=self,
        ):
            return

        try:
            output.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log_console.append(str(exc), preview=False)
            messagebox.showerror("无法创建输出目录", "请检查输出路径和目录写入权限后重试。", parent=self)
            return
        self.clear_log()

        def on_success(_code: int) -> None:
            if not output.is_file():
                self.status_var.set("未找到报价容量 Excel")
                self.log_console.finish("执行失败", "未找到报价容量 Excel", "检查文件和目录后重试。")
                return
            title = {"both": "解析并上传完成", "parse": "解析完成", "upload": "上传完成"}[mode]
            detail = "，已核对网站状态" if mode != "parse" else ""
            self.result_single.configure(text="打开结果 Excel")
            self.show_results(f"{title}{detail}。", (output,))

        self.run_process(
            self.build_command(source, output),
            action='run', cwd=self.paths.daily_pdf_parser_dir,
            status={"both": "正在解析运行日报并上传 PDF、Excel...", "parse": "正在解析运行日报并生成 Excel...", "upload": "正在上传源 PDF 和报价容量 Excel..."}[mode],
            on_success=on_success,
        )

    def open_output_directory(self) -> None:
        output_text = self.output_path.get().strip()
        output = Path(output_text).expanduser() if output_text else Path.home() / "Downloads"
        open_directory(output.parent if output.suffix else output)
