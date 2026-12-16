from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from toolbox_choices import SegmentedGroup, SettingCheckbutton

from .ui.collapsible_summary import ConfigSummaryRow
from .ui.file_list import FileListCard
from .ui.tokens import CARD_GAP, SP_2, px
from .ui.form import FormCard, FormRow, combobox_row, options_row, segmented_row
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

        form = FormCard(self.content, text="上传单元与文件")
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)

        units = segmented_row(form, row=0, label="上传单元", variable=self.unit, choices=self.UNITS)
        billing = FormRow(form, 1, "账单类型")
        billing_row = ttk.Frame(billing.body, style="FormSection.TFrame")
        billing_row.grid(row=0, column=0, sticky="w")
        monthly = SettingCheckbutton(billing_row, text="月度结算单", variable=self.monthly)
        monthly.pack(side="left")
        self._monthly_types = monthly_types = SegmentedGroup(
            billing_row, variable=self.monthly_type, choices=self.MONTHLY_TYPES,
        )
        self.file_warning = tk.StringVar(self)
        self.file_card = FileListCard(
            self.content,
            text="待上传文件",
            add=self.choose_files,
            changed=self.apply_files,
            summary=self._file_card_warning,
            empty_prompt="点击添加待上传私有数据文件",
        )
        self.file_card.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_2), 0))

        def summarize_upload_options():
            verify_text = "上传后回读" if self.verify.get() else "上传后不回读"
            return f"功率预测来源：{self.power_source.get()} · {verify_text}"

        self.options_summary = ConfigSummaryRow(
            self.content,
            summary_fn=summarize_upload_options,
            watch=(self.power_source, self.verify),
            relayout=self.refresh_viewport,
        )
        self.options_summary.grid(row=2, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        self.source_picker = combobox_row(
            self.options_summary.content, row=0, label="功率预测来源",
            variable=self.power_source, values=POWER_SOURCES,
        )
        verify, = options_row(
            self.options_summary.content, row=1, label="上传选项",
            options=(("上传后回读数据状态", self.verify),),
        )
        self.monthly_buttons = monthly_types.buttons
        self.run_button = ttk.Button(self.actions, text="开始上传", command=self.confirm_upload)
        self.place_page_actions(self.run_button)
        self.register_busy_widgets(self.run_button, self.source_picker, monthly, verify,
                                   *units.buttons, *monthly_types.buttons)
        self.monthly.trace_add("write", lambda *_: self.sync_monthly())
        self.monthly_type.trace_add("write", lambda *_: self.sync_monthly())
        self.sync_monthly()

    @staticmethod
    def _toggle(buttons: list[ttk.Widget], enabled: bool) -> None:
        for button in buttons:
            button.state(["!disabled"] if enabled else ["disabled"])

    def sync_monthly(self) -> None:
        enabled = bool(self.monthly.get())
        self._toggle(self.monthly_buttons, enabled and not self.busy)
        if enabled:
            if not self._monthly_types.winfo_manager():
                self._monthly_types.pack(side="left", padx=(px(self, SP_2), 0))
        elif self._monthly_types.winfo_manager():
            self._monthly_types.pack_forget()
        self.summary_type.set(self.monthly_type.get() if enabled else "none")

    def _file_card_warning(self, paths):
        try:
            batches = self.batch_count(paths)
        except OSError:
            batching = "请检查文件是否仍可访问"
        else:
            batching = f"将自动拆分为 {batches} 批上传" if batches > 1 else ""
        return " · ".join(filter(None, (batching, self.file_warning.get())))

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
        self.apply_files(list(dict.fromkeys((*self.selected_paths, *(Path(item) for item in selected)))))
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
        self.file_warning.set(f"已跳过 {len(skipped)} 个不支持的文件" if skipped else "")
        self.file_card.set_paths(files)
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
        self.file_card.set_busy(busy)
        self.sync_monthly()

    def confirm_upload(self) -> None:
        if self.busy or self._source_task_running():
            return
        if not self.selected_paths:
            messagebox.showwarning("缺少文件", "请先选择要上传的文件。", parent=self)
            return
        paths = tuple(self.selected_paths)
        try:
            oversized = [path.name for path in paths if path.stat().st_size > MAX_BYTES]
            count = self.batch_count(paths)
        except OSError:
            messagebox.showerror("文件无法访问", "请重新选择可访问的文件。", parent=self)
            return
        if oversized:
            messagebox.showerror(
                "文件过大", "网站不接受超过 10MB 的单个文件：\n" + "、".join(oversized), parent=self,
            )
            return
        unit = self.unit.get()
        billing = dict(self.MONTHLY_TYPES)[self.monthly_type.get()] if self.monthly.get() else "常规数据"
        verification = "上传后回读数据状态" if self.verify.get() else "上传后不回读数据状态"
        command = self.build_upload_command()
        request = (self.tool_id, dict(unit=unit, files=[str(path) for path in paths],
                                     summary_type=self.summary_type.get(), verify=self.verify.get(),
                                     power_source=self.power_source.get()))
        if not self.confirm_submission(
            "核对私有数据上传", "确认上传",
            (f"目标：清能平台 · {unit}", f"账单类型：{billing}", f"原始功率预测来源：{self.power_source.get()}",
             verification, f"共 {len(paths)} 个文件，将分 {count} 批提交。"), paths,
        ):
            return
        self.clear_log()
        self.run_process(
            command, cwd=self.paths.private_uploader_dir, request=request,
            status="正在上传私有数据...", cancellable=False,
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
            self.add_result_note("\n".join(notices))
        else:
            notices.append("网站返回的逐项结果及回读明细见运行日志。")
            self.show_results("\n".join(notices))

    def start_login(self) -> None:
        self.run_process(
            commands.login(self.paths, self.tool_id), cwd=self.paths.private_uploader_dir,
            status="正在打开登录窗口...", action="login",
        )
