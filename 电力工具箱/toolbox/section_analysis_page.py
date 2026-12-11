from __future__ import annotations

from . import commands

import webbrowser
import queue
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from toolbox_ui_palette import FORM_PADDING
from toolbox_section_topology import applied_path
from toolbox_log_console import user_error_text
from toolbox_choices import SettingCheckbutton

from .file_dialogs import FileDialogState
from .page_support import add_path_row, confirm_clear_files, open_directory, show_file_list_scrollbar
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
        files_frame = ttk.LabelFrame(self.content, text="节点电价文件（支持批量）", padding=FORM_PADDING)
        files_frame.grid(row=0, column=0, sticky="ew")
        files_frame.columnconfigure(0, weight=1)
        file_actions = ttk.Frame(files_frame)
        file_actions.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        self.add_button = ttk.Button(file_actions, text="添加电价文件", command=self.add_files)
        self.add_button.pack(side="left")
        self.remove_button = ttk.Button(file_actions, text="移除选中", command=self.remove_selected)
        self.remove_button.pack(side="left", padx=(8, 0))
        self.clear_button = ttk.Button(file_actions, text="清空列表", command=self.clear_files)
        self.clear_button.pack(side="left", padx=(8, 0))
        self.listbox = tk.Listbox(files_frame, selectmode=tk.EXTENDED, height=4, width=1)
        self.listbox.grid(row=1, column=0, sticky="ew")
        scrollbar = ttk.Scrollbar(files_frame, orient="vertical", command=self.listbox.yview)
        scrollbar.grid(row=1, column=1, sticky="ns")
        self.file_count = tk.StringVar(self)
        ttk.Label(file_actions, textvariable=self.file_count, style="Muted.TLabel").pack(
            side="left", padx=(8, 0)
        )
        self.listbox.configure(yscrollcommand=scrollbar.set)
        self._file_list_buttons = (self.remove_button, self.clear_button)
        self.listbox.bind("<<ListboxSelect>>", lambda _event: self._refresh_file_count())
        self.listbox.bind("<Delete>", lambda _event: self.remove_selected())
        show_file_list_scrollbar(self.listbox, files_frame, row=3)
        self.set_files(self.file_dialogs.last_files("section_analysis_input"))

        settings = ttk.LabelFrame(self.content, text="分析设置", padding=FORM_PADDING)
        settings.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        topology_button = add_path_row(
            settings,
            row=0,
            label="拓扑名单",
            variable=self.topology_path,
            command=self.choose_topology,
            button_text="选择文件",
        )
        output_button = add_path_row(
            settings,
            row=1,
            label="结果目录",
            variable=self.output_root,
            command=self.choose_output_root,
            button_text="选择目录",
        )
        self.browser_editor_button = ttk.Button(settings, text="编辑拓扑", command=self.open_browser_editor)
        self.browser_editor_button.grid(row=0, column=3, sticky="w", padx=(8, 0), pady=5)
        ttk.Label(settings, text="价差阈值（元/MWh，严格大于）").grid(row=2, column=0, sticky="w", pady=5)
        ttk.Entry(settings, textvariable=self.threshold, width=12).grid(row=2, column=1, sticky="w", pady=5)
        keep = SettingCheckbutton(settings, text="同时交付清洗工作簿", variable=self.keep_processed)
        keep.grid(row=2, column=2, columnspan=2, sticky="w", pady=5)
        self.run_button = ttk.Button(self.actions, text="开始分析", command=self.start_analysis)
        self.run_button.pack(side="left")
        self.open_output_button = ttk.Button(
            self.actions, text="打开结果目录",
            command=lambda: open_directory(Path(self.output_root.get()).expanduser()),
        )
        self.open_output_button.pack(side="left", padx=(8, 0))
        self.register_busy_widgets(
            self.add_button,
            self.remove_button,
            self.clear_button,
            self.run_button,
            self.browser_editor_button,
            topology_button,
            output_button,
            keep,
            *(child for child in settings.winfo_children() if isinstance(child, ttk.Entry)),
        )
        if not self.files:
            self.append_log("请添加日前或实时节点电价 Excel 后开始分析。")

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
        self.files = list(paths)
        self.listbox.delete(0, "end")
        for path in self.files:
            self.listbox.insert("end", f"{path.name} ({path.parent})")
        self._refresh_file_count()

    def set_busy(self, busy: bool, status: str = "") -> None:
        super().set_busy(busy, status)
        self.listbox.configure(state="disabled" if busy else "normal")
        self._refresh_file_count()

    def _refresh_file_count(self) -> None:
        remove, clear = self._file_list_buttons
        remove.state(["!disabled" if not self.busy and self.listbox.curselection() else "disabled"])
        clear.state(["!disabled" if not self.busy and self.files else "disabled"])
        self.file_count.set(f"{len(self.files)} 个文件" if self.files else "未添加文件")

    def add_files(self) -> None:
        selected = filedialog.askopenfilenames(
            title="选择节点电价 Excel",
            initialdir=str(self.file_dialogs.initial_directory("section_analysis_input")),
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
            self.file_dialogs.remember_files("section_analysis_input", self.files)

    def remove_selected(self) -> None:
        if self.busy:
            return
        indices = self.listbox.curselection()
        for index in reversed(indices):
            del self.files[index]
            self.listbox.delete(index)
        if indices:
            self._refresh_file_count()
            self.file_dialogs.remember_files("section_analysis_input", self.files)

    def clear_files(self) -> None:
        if self.busy or not confirm_clear_files(self, len(self.files)):
            return
        self.set_files([])
        self.file_dialogs.remember_files("section_analysis_input", self.files)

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
        if not self.files:
            messagebox.showwarning("缺少文件", "请先添加至少一个节点电价 Excel。", parent=self)
            return
        topology_path = Path(self.topology_path.get().strip()).expanduser()
        if not topology_path.is_file():
            messagebox.showerror("拓扑文件不存在", str(topology_path), parent=self)
            return
        output_root = Path(self.output_root.get().strip()).expanduser()
        try:
            threshold = number(self.threshold.get(), "价差阈值")
        except ValueError as exc:
            messagebox.showerror("价差阈值无效", str(exc), parent=self)
            return
        try:
            output_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.log_console.append(str(exc), preview=False)
            messagebox.showerror("无法创建结果目录", user_error_text(exc, fallback="请检查路径及访问权限。"), parent=self)
            return
        selected_files = list(self.files)
        keep_processed = self.keep_processed.get()
        self.clear_log()
        command = self.build_command(
            selected_files,
            output_root,
            topology_path,
            threshold,
            keep_processed=keep_processed,
        )

        def on_success(_code: int) -> None:
            results = [output_root / result_html_name(source) for source in selected_files]
            existing = [path for path in results if path.is_file()]
            cleaned = [output_root / f"{source.stem}_500kV去重.xlsx" for source in selected_files] if keep_processed else []
            self.show_results(f"已找到 {len(existing)} / {len(results)} 份分析网页。", [*existing, *cleaned])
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
