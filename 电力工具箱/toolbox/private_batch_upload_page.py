from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from toolbox_ui_palette import FORM_PADDING
from toolbox_choices import SegmentedGroup, SettingCheckbutton

from . import commands
from .file_dialogs import FileDialogState
from .runtime import TaskRegistry, ToolPaths
from .widgets import ToolPage
from .tasks import TaskState
from .tool_contracts import POWER_SOURCES

# 与网站一致：单批最多 12 个文件、合计不超过 10MB；超出部分由脚本自动拆批。
MAX_FILES = 12
MAX_BYTES = 10 * 1024 * 1024
FILE_TYPES = (".xlsx", ".xls", ".csv", ".pdf", ".zip")


class PrivateBatchUploadPage(ToolPage):
    tool_id = 'private-batch-upload'
    UNITS = (("海风", "海风"), ("鮀莲", "鮀莲"), ("归湖", "归湖"),
             ("东莞", "东莞"), ("汕头", "汕头"), ("海门", "海门"))
    # 月度结算单是可选项：不勾选就不带 summaryType，勾选后才需要区分正式／临时。
    MONTHLY_TYPES = (("formal", "正式账单"), ("temporary", "临时账单"))

    def __init__(self, parent: tk.Misc, paths: ToolPaths, registry: TaskRegistry) -> None:
        super().__init__(
            parent,
            registry=registry,
            title="私有数据批量上传",
            actions_below_content=True,
        )
        self.paths = paths
        self._file_dialogs: FileDialogState | None = None
        self.selected_paths: list[Path] = []
        self.unit = tk.StringVar(master=self, value="海风")
        self.monthly = tk.BooleanVar(master=self, value=False)
        self.monthly_type = tk.StringVar(master=self, value="formal")
        self.summary_type = tk.StringVar(master=self, value="none")
        self.verify = tk.BooleanVar(master=self, value=True)
        self.power_source = tk.StringVar(master=self, value=POWER_SOURCES[0])
        self.selection_var = tk.StringVar(master=self, value="未选择文件")
        self.summary_var = tk.StringVar(master=self, value="")

        form = ttk.LabelFrame(self.content, text="上传单元与文件", padding=FORM_PADDING)
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="上传单元").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=(0, 8))
        units = SegmentedGroup(form, variable=self.unit, choices=self.UNITS)
        units.grid(row=0, column=1, sticky="w", pady=(0, 8))

        ttk.Label(form, text="账单类型").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=(0, 8))
        billing = ttk.Frame(form)
        billing.grid(row=1, column=1, sticky="w", pady=(0, 8))
        SettingCheckbutton(billing, text="月度结算单", variable=self.monthly).pack(side="left")
        monthly_types = SegmentedGroup(billing, variable=self.monthly_type, choices=self.MONTHLY_TYPES)
        monthly_types.pack(side="left", padx=(12, 0))

        ttk.Label(form, text="原始功率预测数据来源").grid(row=4, column=0, sticky="w", pady=5)
        self.source_picker = ttk.Combobox(form, textvariable=self.power_source, values=POWER_SOURCES, state="readonly")
        self.source_picker.grid(row=4, column=1, sticky="w", pady=5)
        self.choose_button = ttk.Button(form, text="选择上传文件", command=self.choose_files)
        self.choose_button.grid(row=2, column=0, sticky="w")
        self.summary_label = ttk.Label(form, textvariable=self.summary_var, style="Muted.TLabel")
        self.summary_label.grid(row=2, column=1, sticky="w")
        files = ttk.Frame(form)
        files.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        files.columnconfigure(0, weight=1)
        self.file_list = tk.Listbox(files, height=1, width=1, exportselection=False)
        self.file_list.insert("end", "未选择文件")
        self.file_list.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(files, orient="vertical", command=self.file_list.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.file_list.configure(yscrollcommand=scroll.set)
        self.summary_var.trace_add("write", lambda *_: self._toggle_summary())

        self.monthly_buttons = monthly_types.buttons
        self.run_button = ttk.Button(self.actions, text="开始上传", command=self.confirm_upload)
        self.run_button.pack(side="left")
        verify = SettingCheckbutton(self.actions, text="上传后回读数据状态", variable=self.verify)
        verify.pack(side="left", padx=(12, 0))
        self.register_busy_widgets(
            self.choose_button, self.run_button, verify, *units.buttons, *monthly_types.buttons,
        )
        self.monthly.trace_add("write", lambda *_: self.sync_monthly())
        self.monthly_type.trace_add("write", lambda *_: self.sync_monthly())
        self.sync_monthly()
        self._toggle_summary()

    @staticmethod
    def _toggle(buttons: list[ttk.Widget], enabled: bool) -> None:
        for button in buttons:
            button.state(["!disabled"] if enabled else ["disabled"])

    def sync_monthly(self) -> None:
        enabled = bool(self.monthly.get())
        self._toggle(self.monthly_buttons, enabled)
        self.summary_type.set(self.monthly_type.get() if enabled else "none")

    def _toggle_summary(self) -> None:
        # 没有内容时不占行高，避免表单里出现空白块。
        if self.summary_var.get().strip():
            self.summary_label.grid()
        else:
            self.summary_label.grid_remove()

    def set_busy(self, busy: bool, status: str = "") -> None:
        super().set_busy(busy, status)
        if not busy:
            # 忙碌结束会把按钮恢复成 normal，这里按当前选择再收敛一次。
            self.sync_monthly()

    @property
    def file_dialogs(self) -> FileDialogState:
        if self._file_dialogs is None:
            self._file_dialogs = FileDialogState(self.paths.file_dialog_settings)
        return self._file_dialogs

    def choose_files(self) -> None:
        selected = filedialog.askopenfilenames(
            title="选择要上传的私有数据文件",
            initialdir=str(self.file_dialogs.initial_directory("private_batch_upload")),
            filetypes=[("表格与压缩包", "*.xlsx *.xls *.csv *.pdf *.zip"), ("所有文件", "*.*")],
            parent=self,
        )
        if not selected:
            return
        self.apply_files([Path(item) for item in selected])
        self.file_dialogs.remember_directory("private_batch_upload", Path(selected[0]).parent)

    def apply_files(self, paths: list[Path]) -> None:
        files: list[Path] = []
        skipped: list[str] = []
        for path in paths:
            if not path.is_file() or path.name.startswith("~$") or path.suffix.lower() not in FILE_TYPES:
                skipped.append(path.name)
                continue
            files.append(path)
        self.selected_paths = files
        total = sum(path.stat().st_size for path in files)
        self.selection_var.set("\n".join(path.name for path in files) if files else "未选择文件")
        names = self.selection_var.get().splitlines()
        self.file_list.delete(0, "end")
        self.file_list.insert("end", *names)
        self.file_list.configure(height=min(5, len(names)))
        lines = []
        if files:
            batches = self.batch_count(files)
            size = f"{total / 1048576:.2f}MB" if total >= 1048576 else f"{total / 1024:.0f}KB"
            lines.append(f"已选择 {len(files)} 个文件，合计 {size}，将分 {batches} 批上传。")
        if skipped:
            lines.append(f"已跳过不支持的 {len(skipped)} 个文件：{'、'.join(skipped)}")
        self.summary_var.set("\n".join(lines))

    @staticmethod
    def batch_count(paths: list[Path]) -> int:
        if not paths:
            return 0
        batches, count, size = 1, 0, 0
        for path in paths:
            current = path.stat().st_size
            if count >= MAX_FILES or size + current > MAX_BYTES:
                batches += 1
                count, size = 0, 0
            count += 1
            size += current
        return batches

    def build_upload_command(self) -> list[str]:
        return commands.private_batch(
            self.paths, self.unit.get(), self.selected_paths,
            summary_type=self.summary_type.get(), verify=self.verify.get(), power_source=self.power_source.get(),
        )

    def set_busy(self, busy: bool, status: str = "") -> None:
        super().set_busy(busy, status)
        self.source_picker.configure(state="disabled" if busy else "readonly")

    def confirm_upload(self) -> None:
        if self.busy:
            return
        if not self.selected_paths:
            messagebox.showwarning("缺少文件", "请先选择要上传的文件。", parent=self)
            return
        oversized = [path.name for path in self.selected_paths if path.stat().st_size > MAX_BYTES]
        if oversized:
            messagebox.showerror(
                "文件过大", "网站不接受超过 10MB 的单个文件：\n" + "、".join(oversized), parent=self,
            )
            return
        unit = self.unit.get()
        count = self.batch_count(self.selected_paths)
        billing = dict(self.MONTHLY_TYPES)[self.monthly_type.get()] if self.monthly.get() else "常规数据"
        verification = "上传后回读数据状态" if self.verify.get() else "上传后不回读数据状态"
        files = "\n".join(path.name for path in self.selected_paths[:6])
        if len(self.selected_paths) > 6:
            files += "\n完整文件清单见页面。"
        if not messagebox.askokcancel(
            "确认上传",
            f"确认把 {len(self.selected_paths)} 个文件上传到「{unit}」？\n\n"
            + files
            + f"\n\n账单类型  {billing}\n{verification}\n将分 {count} 批上传。",
            parent=self,
        ):
            return
        self.clear_log()
        self.run_process(
            self.build_upload_command(), cwd=self.paths.private_uploader_dir,
            status="正在上传私有数据...",
            on_success=lambda _: self._show_upload_result(),
        )

    def _finish_snapshot(self, snapshot, callback) -> None:
        super()._finish_snapshot(snapshot, callback)
        if snapshot.state in {TaskState.FAILED, TaskState.CANCELLED}:
            self._show_upload_result(incomplete=True)

    def _show_upload_result(self, *, incomplete: bool = False) -> None:
        lines = [line.strip() for line in self.log_console.contents().splitlines()]
        progress = next((line for line in reversed(lines) if line.startswith("上传进度：")), "")
        if incomplete and not progress:
            return
        notices = [progress or "私有数据上传完成。"]
        failed = [line for line in lines if line.startswith("失败：")]
        notices.extend(failed[:5])
        if incomplete:
            notices.append("只重选已核实失败的文件。网站返回的逐项结果及回读明细见运行日志。")
        else:
            notices.append("网站返回的逐项结果及回读明细见运行日志。")
        self.show_results("\n".join(notices))

    def start_login(self) -> None:
        self.run_process(
            commands.login(self.paths, self.tool_id), cwd=self.paths.private_uploader_dir,
            status="正在打开登录窗口...", action="login",
        )
