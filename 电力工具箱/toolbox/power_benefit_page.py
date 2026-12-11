from __future__ import annotations

from toolbox_ui_palette import FORM_PADDING
from toolbox_log_console import user_error_text

from . import commands

import tkinter as tk
from toolbox_choices import SettingCheckbutton
from toolbox_file_button import FileSelectButton

from datetime import date
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .file_dialogs import FileDialogState
from .page_support import DATE_INPUT_ERROR, add_date_row, open_directory, parse_date_input
from .runtime import TaskRegistry, ToolPaths, python_executable
from .tool_contracts import WORKBOOK_PREVIEW_ACTION
from .widgets import ToolPage


DEFAULT_DIRECTORY = Path.home() / "Desktop" / "日常工作"
DEFAULT_NAMES = ("功率预测调整收益统计-归湖.xlsx", "功率预测调整收益统计-鮀莲(2)(2).xlsx", "海风博弈收益统计-新.xlsx")


class PowerBenefitUpdatePage(ToolPage):
    tool_id = 'power-benefit'
    def __init__(self, parent: tk.Misc, paths: ToolPaths, registry: TaskRegistry,
                 *, today: date | None = None) -> None:
        super().__init__(parent, registry=registry, title="功率调整收益统计表更新",
                         actions_below_content=True)
        self.paths = paths
        self.file_dialogs = FileDialogState(paths.file_dialog_settings)
        self.workbooks = [
            tk.StringVar(master=self, value=self.file_dialogs.last_file(f"power_benefit_{index}", DEFAULT_DIRECTORY / name))
            for index, name in enumerate(DEFAULT_NAMES)
        ]
        self.selected = [tk.BooleanVar(master=self, value=False) for _ in DEFAULT_NAMES]
        self.start_date = tk.StringVar(master=self, value="")
        self.end_date = tk.StringVar(master=self, value=(today or date.today()).isoformat())
        self.overwrite = tk.BooleanVar(master=self, value=True)
        self.create_backup = tk.BooleanVar(master=self, value=False)
        form = ttk.LabelFrame(self.content, text="更新设置", padding=FORM_PADDING)
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        add_date_row(
            form, row=0, start_variable=self.start_date, end_variable=self.end_date,
            label="日期范围", start_optional=True)
        self.date_hint = ttk.Label(form, style="Muted.TLabel")
        self.date_hint.grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 6))
        self.station_checkbuttons = []
        inputs = []
        for index, station in enumerate(("归湖", "鮀莲", "海风")):
            row = index + 2
            button = SettingCheckbutton(form, text=station, variable=self.selected[index])
            button.grid(row=row, column=0, sticky="w", padx=(0, 8), pady=3)
            self.station_checkbuttons.append(button)
            entry = ttk.Entry(form, textvariable=self.workbooks[index], width=12)
            entry.grid(row=row, column=1, sticky="ew", pady=3)
            picker = FileSelectButton(form, text=f"选择{station}工作簿", command=lambda i=index: self.choose_workbook(i))
            picker.grid(row=row, column=2, sticky="w", padx=(8, 0), pady=3)
            inputs.extend((entry, picker))
        self.selected[2].trace_add("write", self._update_date_hint)
        self._update_date_hint()

        options = ttk.Frame(self.content)
        options.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        overwrite = SettingCheckbutton(options, text="覆盖非空单元格", variable=self.overwrite)
        overwrite.grid(row=0, column=0, sticky="w")
        backup = SettingCheckbutton(options, text="写入前生成时间戳备份", variable=self.create_backup)
        backup.grid(row=0, column=1, sticky="w", padx=(12, 0))
        self.update_button = ttk.Button(self.actions, text="抓取并更新", command=self.start_update)
        self.update_button.pack(side="left")
        preview = ttk.Button(self.actions, text=WORKBOOK_PREVIEW_ACTION[1],
                             command=lambda: self.start_update(dry_run=True))
        preview.pack(side="left", padx=(8, 0))
        ttk.Button(self.actions, text="打开工作簿目录", command=self.open_workbook_directory).pack(
            side="left", padx=(8, 0))
        mapping = self.disclosure(self.content, 2, "更新口径")
        ttk.Label(mapping, text=(
            "归湖/鮀莲：C 原始功率；J 申报功率；K 日前电量；L 日前电价；M 上网电量；N 实时电价。\n"
            "海风：C 原始功率；R 申报功率；N 上网电量；M 日前电价；O 实时电价。覆盖所选日期内五列的值及公式。\n"
            "均按运行日期匹配 0–23 点，每列 24 个数。归湖、鮀莲未勾选“覆盖非空单元格”时只补空白；勾选后覆盖已有数值，公式单元格仍跳过。\n"
            "模板缺少所选日期或月份时，列出缺失日期并停止，不会仅更新部分日期。\n"
            "保留模板格式及其他收益公式；未发布字段保留原值，后续运行继续更新。"),
            justify="left").grid(row=0, column=0, sticky="w")
        self.register_busy_widgets(*inputs, *self.station_checkbuttons, overwrite, backup,
                                   self.update_button, preview)

    def _update_date_hint(self, *_args) -> None:
        self.date_hint.configure(text="海风必填开始日期" if self.selected[2].get()
                                 else "开始日期留空时检查历史空白，结束日期为 D")

    def open_workbook_directory(self) -> None:
        workbooks = [value.get().strip() for value, selected in zip(self.workbooks, self.selected)
                     if selected.get() and value.get().strip()]
        path = workbooks[0] if workbooks else self.workbooks[0].get().strip()
        open_directory(Path(path).expanduser().parent if path else DEFAULT_DIRECTORY)

    def choose_workbook(self, index: int) -> None:
        key = f"power_benefit_{index}"
        selected = filedialog.askopenfilename(
            title="选择功率预测调整收益统计工作簿", parent=self,
            initialdir=str(self.file_dialogs.initial_directory(key, self.workbooks[index].get())),
            filetypes=[("Excel 文件", "*.xlsx")])
        if selected:
            self.workbooks[index].set(selected)
            self.file_dialogs.remember_file(key, selected)

    def build_update_command(self, workbooks: list[Path], end_date: date, *,
                             start_date: date | None, create_backup: bool, dry_run: bool = False) -> list[str]:
        return commands.power_benefit(
            self.paths, workbooks, end_date, start_date=start_date,
            create_backup=create_backup, overwrite=self.overwrite.get(), dry_run=dry_run,
        )

    def start_update(self, *, dry_run: bool = False) -> None:
        workbooks = [Path(value.get().strip()).expanduser()
                     for value, selected in zip(self.workbooks, self.selected) if selected.get()]
        try:
            if not workbooks:
                raise ValueError("请至少选择一个工作簿。")
            for path in workbooks:
                if not path.is_file() or path.suffix.lower() != ".xlsx":
                    raise ValueError(f"请选择有效的 Excel 工作簿：\n{path}")
                if sum(station in path.name for station in ("归湖", "鮀莲", "海风")) != 1:
                    raise ValueError("文件名必须包含且仅包含归湖、鮀莲或海风中的一个名称。")
            try:
                start = parse_date_input(self.start_date.get()) if self.start_date.get().strip() else None
                end = parse_date_input(self.end_date.get())
            except ValueError:
                raise ValueError(DATE_INPUT_ERROR) from None
            if any("海风" in path.name for path in workbooks) and start is None:
                raise ValueError("海风覆盖更新必须填写开始日期。")
            if start and start > end:
                raise ValueError("截止日期不能早于开始日期。")
        except ValueError as exc:
            messagebox.showerror("更新设置无效", user_error_text(exc, fallback="请检查输入后重试。"), parent=self)
            return
        create_backup = self.create_backup.get()
        if not dry_run and (self.overwrite.get() or any("海风" in path.name for path in workbooks)):
            dates = f"{start.isoformat()} 至 {end.isoformat()}" if start else f"截至 {end.isoformat()}"
            overwrite_note = []
            if self.overwrite.get() and any("海风" not in path.name for path in workbooks):
                overwrite_note.append("归湖、鮀莲按所选工作簿覆盖已有数值，保留公式。")
            if any("海风" in path.name for path in workbooks):
                overwrite_note.append("海风覆盖目标五列的值及公式。")
            targets = "\n".join(str(path) for path in workbooks)
            backup_note = "写入前生成备份" if create_backup else "写入前不生成备份"
            detail = "\n".join(overwrite_note)
            if not messagebox.askyesno(
                "确认覆盖工作簿", f"{targets}\n\n日期范围  {dates}\n{detail}\n{backup_note}",
                icon=messagebox.WARNING, default=messagebox.NO, parent=self,
            ):
                return
        self.clear_log()
        self.run_process(self.build_update_command(
            workbooks, end, start_date=start, create_backup=create_backup, dry_run=dry_run),
            action="preview" if dry_run else "run", cwd=self.paths.power_benefit_update_dir,
            status="正在预览功率调整收益统计表变更..." if dry_run else "正在补齐功率调整收益统计表...",
            on_success=lambda _: self.show_results(
                "预览完成，待写变更见运行日志。" if dry_run else "任务已完成，写入及待发布数据见运行日志。",
                () if dry_run else workbooks))
