from __future__ import annotations

from .ui.collapsible_summary import ConfigSummaryRow
from .ui.file_list import FileListCard
from .ui.tokens import CARD_GAP, SP_2, px
from .ui.form import FormCard, FormRow, options_row, validate_rows
from . import commands

import webbrowser
import queue
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from toolbox_section_topology import applied_path
from toolbox_log_console import user_error_text

from .file_dialogs import FileDialogState
from .page_support import add_path_chip_row, confirm_clear_files, open_directory
from .runtime import TaskRegistry, ToolPaths
from .widgets import ToolPage
from .workflows import number


def result_html_name(source: Path) -> str:
    return f"{Path(source).stem}_500kV分析.html"


class SectionAnalysisPage(ToolPage):
    tool_id = 'section-analysis'
    def __init__(
        self,
        parent: tk.Misc,
        paths: ToolPaths,
        registry: TaskRegistry,
        *,
        open_results_automatically: bool = True,
    ) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="500kV断面分析",
            actions_below_content=True,
        )
        self.paths = paths
        self.open_results_automatically = open_results_automatically
        self.file_dialogs = FileDialogState(paths.file_dialog_settings)
        self.files: list[Path] = []
        self.threshold = tk.StringVar(master=self, value="80")
        self.keep_processed = tk.BooleanVar(master=self, value=False)
        self.output_root = tk.StringVar(
            master=self,
            value=str(Path.home() / "Downloads"),
        )
        self.topology_path = tk.StringVar(
            master=self,
            value=self.file_dialogs.last_file(
                "section_analysis_topology",
                applied_path() if applied_path().exists() else paths.section_analysis_topology,
            ),
        )
        self.file_card = FileListCard(
            self.content,
            text="节点电价文件（支持批量）",
            add=self.add_files,
            changed=self._save_selected_files,
            empty_prompt="点击添加日前或实时节点电价 Excel 文件",
        )
        self.file_card.grid(row=0, column=0, sticky="ew")
        self.set_files(self.file_dialogs.last_files("section_analysis_input"))

        def summarize_section():
            topo = Path(self.topology_path.get().strip() or "拓扑名单").name
            out = Path(self.output_root.get().strip() or "Downloads").name
            extra = " · 保留清洗表" if self.keep_processed.get() else ""
            return f"拓扑 {topo} · 阈值 {self.threshold.get().strip() or '80'} · 输出至 {out}{extra}"

        self.config_summary = ConfigSummaryRow(
            self.content,
            summary_fn=summarize_section,
            watch=(self.topology_path, self.output_root, self.threshold, self.keep_processed),
            relayout=self.refresh_viewport,
        )
        self.config_summary.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        settings = self.config_summary.content
        self.topology_button = add_path_chip_row(
            settings,
            row=0,
            label="拓扑名单",
            variable=self.topology_path,
            command=self.choose_topology,
            required=True,
            extra_action=("编辑拓扑", self.open_browser_editor),
        )
        self.output_button = add_path_chip_row(
            settings,
            row=1,
            label="结果目录",
            variable=self.output_root,
            command=self.choose_output_root,
            kind="dir", writable=True, allow_new=True,
        )
        self.browser_editor_button = self.topology_button.extra_action
        threshold_row = FormRow(settings, 2, "价差阈值", required=True, hint="元/MWh，严格大于")
        self.threshold_entry = entry = ttk.Entry(threshold_row.body, textvariable=self.threshold, width=12)
        entry.form_row = threshold_row
        entry.grid(row=0, column=0, sticky="w")

        def validate_threshold():
            try:
                number(self.threshold.get(), "价差阈值")
            except ValueError as error:
                return entry, str(error)
            return None, None

        threshold_row.bind_fields((entry,), (self.threshold,), validate_threshold)
        keep, = options_row(settings, row=3, label="输出选项",
                            options=(("同时交付清洗工作簿", self.keep_processed),))
        self.run_button = ttk.Button(self.actions, text="开始分析", command=self.start_analysis)
        self.open_output_button = ttk.Button(
            self.actions, text="打开输出目录",
            command=lambda: open_directory(Path(self.output_root.get()).expanduser()),
        )
        self.output_button.use_footer_folder()
        self._output_directory = self.output_button.folder_path
        self.place_page_actions(self.run_button, self.open_output_button)
        self.register_busy_widgets(
            self.run_button,
            self.browser_editor_button,
            self.topology_button,
            self.output_button,
            keep,
            entry,
        )

    def confirm_close(self) -> bool:
        browser = getattr(self, '_browser_editor', None)
        if browser is not None and browser.dirty:
            return messagebox.askyesno('浏览器编辑尚未保存',
                                      '请在网页保存草稿或导出备份。仍要关闭工具箱及本机编辑服务吗？', parent=self)
        return True

    def open_browser_editor(self) -> None:
        from toolbox_topology_web import BrowserEditor
        browser = getattr(self, '_browser_editor', None)
        try:
            if browser is None or browser.closed:
                browser = self._browser_editor = BrowserEditor(
                    input_path=self.files[0] if len(self.files) == 1 else None)
                self._browser_poll_id = self.after(250, self._poll_browser_editor)
            if not webbrowser.open_new_tab(browser.url):
                messagebox.showerror('浏览器编辑', '无法打开默认浏览器，请检查系统默认浏览器设置。', parent=self)
        except (OSError, ValueError) as exc:
            self.log_console.append(str(exc), preview=False)
            messagebox.showerror("浏览器编辑", user_error_text(exc, fallback="无法打开浏览器编辑器，请查看日志。"), parent=self)

    def _poll_browser_editor(self) -> None:
        browser = getattr(self, '_browser_editor', None)
        if browser is None or browser.closed:
            return
        while True:
            try:
                path = browser.applied.get_nowait()
            except queue.Empty:
                break
            self.topology_path.set(str(path))
            self.file_dialogs.remember_file("section_analysis_topology", path)
            self.append_log('浏览器编辑的拓扑已应用，后续分析使用该快照。')
        self._browser_poll_id = self.after(250, self._poll_browser_editor)

    def destroy(self) -> None:
        poll_id = getattr(self, '_browser_poll_id', None)
        if poll_id is not None:
            self.after_cancel(poll_id)
        browser = getattr(self, '_browser_editor', None)
        if browser is not None:
            browser.close()
        super().destroy()

    def set_files(self, paths: list[Path]) -> None:
        self._reset_retry_label()
        self.files = list(paths)
        self.file_card.set_paths(self.files)

    def _save_selected_files(self, paths):
        self.set_files(paths)
        self.file_dialogs.remember_files("section_analysis_input", self.files)

    def set_busy(self, busy: bool, status: str = "") -> None:
        super().set_busy(busy, status)
        self.file_card.set_busy(busy)

    def add_files(self) -> None:
        selected = filedialog.askopenfilenames(
            title="选择节点电价 Excel",
            initialdir=str(self.file_dialogs.initial_directory("section_analysis_input")),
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

    def choose_topology(self) -> None:
        selected = filedialog.askopenfilename(
            title="选择拓扑 Markdown 或已应用的编辑拓扑 JSON",
            initialdir=str(Path(self.topology_path.get()).expanduser().parent),
            filetypes=[("拓扑文件", "*.md *.json"), ("所有文件", "*.*")],
            parent=self,
        )
        if selected:
            self.topology_path.set(selected)
            self.file_dialogs.remember_file("section_analysis_topology", selected)

    def choose_output_root(self) -> None:
        selected = filedialog.askdirectory(
            title="选择结果根目录",
            initialdir=str(
                self.file_dialogs.initial_directory(
                    "section_analysis_output",
                    self.output_root.get(),
                )
            ),
            parent=self,
        )
        if selected:
            self.output_root.set(selected)
            self.file_dialogs.remember_directory("section_analysis_output", selected)

    def build_command(
        self,
        files: list[Path],
        output_root: Path,
        topology_path: Path,
        threshold: float = 80.0,
        *, keep_processed: bool = False,
    ) -> list[str]:
        return commands.section_analysis(self.paths, files, output_root, topology_path, threshold,
                                         keep_processed=keep_processed)

    def start_analysis(self) -> None:
        if self.busy or self._source_task_running():
            return
        if not self.files:
            messagebox.showwarning("缺少文件", "请先添加至少一个节点电价 Excel。", parent=self)
            return
        if not validate_rows(self.topology_button, self.output_button, self.threshold_entry):
            return
        topology_path = Path(self.topology_path.get().strip()).expanduser()
        output_root = Path(self.output_root.get().strip()).expanduser()
        threshold = number(self.threshold.get(), "价差阈值")
        selected_files = list(self.files)
        keep_processed = self.keep_processed.get()
        results = [output_root / result_html_name(source) for source in selected_files]
        cleaned = [output_root / f"{source.stem}_500kV去重.xlsx" for source in selected_files] if keep_processed else []
        existing = tuple(path for path in (*results, *cleaned) if path.exists())
        if existing and not self.confirm_submission(
            "覆盖已有断面分析结果", "确认覆盖并分析", (f"本次分析 {len(selected_files)} 份节点电价 Excel。",),
            existing,
        ):
            return
        try:
            output_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log_console.append(str(exc), preview=False)
            self.output_button.form_row.reject(user_error_text(exc, fallback="请检查路径及访问权限。"))
            return
        self.clear_log()
        command = self.build_command(
            selected_files,
            output_root,
            topology_path,
            threshold,
            keep_processed=keep_processed,
        )

        def on_success(_code: int) -> None:
            existing = [path for path in results if path.is_file()]
            primary = existing[0] if len(results) == len(existing) == 1 else None
            self.show_results(f"已找到 {len(existing)} / {len(results)} 份分析网页。",
                              [*existing, *(path for path in cleaned if path.is_file())],
                              primary=primary, labels={primary: "打开分析网页"} if primary else {})
            self.append_log(f"已生成 {len(existing)} 个分析网页。")
            if not self.open_results_automatically:
                return
            for source in selected_files:
                html = output_root / result_html_name(source)
                if not html.is_file():
                    self.append_log(f"未找到分析网页，无法自动打开：{html}")
                    continue
                try:
                    opened = webbrowser.open_new_tab(html.resolve().as_uri())
                except (OSError, webbrowser.Error) as exc:
                    self.append_log(f"自动打开网页失败：{exc}；网页位置：{html}")
                else:
                    if not opened:
                        self.append_log(f"浏览器未能打开网页，请从结果目录访问：{html}")

        self.run_process(
            command,
            action='run', cwd=self.paths.section_analysis_dir,
            status="正在生成500kV断面分析...",
            on_success=on_success,
        )
