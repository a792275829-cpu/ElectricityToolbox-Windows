from __future__ import annotations

from toolbox_log_console import user_error_text

from . import commands

import tkinter as tk

from datetime import date
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .file_dialogs import FileDialogState
from .page_support import open_directory, parse_date_input
from .ui.form import validate_rows
from .runtime import TaskRegistry, ToolPaths, python_executable
from .workbook_ui import WorkbookUpdatePage


DEFAULT_DIRECTORY = Path.home() / "Desktop" / "日常工作"
DEFAULT_NAMES = ("功率预测调整收益统计-归湖.xlsx", "功率预测调整收益统计-鮀莲(2)(2).xlsx", "海风博弈收益统计-新.xlsx")


class PowerBenefitUpdatePage(WorkbookUpdatePage):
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
        self.build_update_form("日期范围", start_optional=True)
        self.add_station_targets(
            (name, self.selected[index], self.workbooks[index], lambda i=index: self.choose_workbook(i))
            for index, name in enumerate(("归湖", "鮀莲", "海风"))
        )
        self.add_write_options(
            rules_text=(
                "归湖/鮀莲：C 原始功率；J 申报功率；K 日前电量；L 日前电价；M 上网电量；N 实时电价。\n"
                "海风：C 原始功率；R 申报功率；N 上网电量；M 日前电价；O 实时电价。覆盖所选日期内五列的值及公式。\n"
                "均按运行日期匹配 0–23 点，每列 24 个数。归湖、鮀莲未勾选“覆盖非空单元格”时只补空白；勾选后覆盖已有数值，公式单元格仍跳过。\n"
                "模板缺少所选日期或月份时，列出缺失日期并停止，不会仅更新部分日期。\n"
                "保留模板格式及其他收益公式；未发布字段保留原值，后续运行继续更新。"
            ),
        )
        self.add_update_actions(preview=True)

    def station_date_hint(self) -> str:
        offshore = self.selected[2].get()
        self.dates.require_start(offshore)
        if offshore:
            return "海风须填开始日期，始终覆盖五列（含公式）"
        return "开始日期留空时检查历史空白"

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
        if self.busy or self._source_task_running():
            return
        if not validate_rows(self.dates, *self.station_file_buttons):
            return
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
            start = parse_date_input(self.start_date.get()) if self.start_date.get().strip() else None
            end = parse_date_input(self.end_date.get())
            if any("海风" in path.name for path in workbooks) and start is None:
                entry = self.dates.start_entry
                self.dates.form_row.set_error("海风覆盖更新必须填写开始日期。", entry)
                self.dates.form_row.focus(entry)
                return
        except ValueError as exc:
            messagebox.showerror("更新设置无效", user_error_text(exc, fallback="请检查输入后重试。"), parent=self)
            return
        create_backup = self.create_backup.get()
        command = self.build_update_command(workbooks, end, start_date=start, create_backup=create_backup,
                                            dry_run=dry_run)
        dates = f"{start.isoformat()} 至 {end.isoformat()}" if start else f"截至 {end.isoformat()}"
        revision = self._preview_revision
        if not dry_run:
            overwrite_note = []
            if any("海风" not in path.name for path in workbooks):
                overwrite_note.append("归湖、鮀莲覆盖已有数值，保留公式。" if self.overwrite.get()
                                      else "归湖、鮀莲仅补空，保留已有数据和公式。")
            if any("海风" in path.name for path in workbooks):
                overwrite_note.append("海风覆盖目标五列的值及公式。")
            backup_note = "写入前生成备份" if create_backup else "写入前不生成备份"
            if not self.confirm_submission(
                "更新功率调整收益原表", "确认更新原表", (), workbooks,
                risk_level="warning" if self.overwrite.get() or any("海风" in path.name for path in workbooks) else "info",
                summary_rows=(("日期范围", dates), ("写入策略", "\n".join(overwrite_note)), ("备份保护", backup_note)),
            ):
                return
        self.clear_log()
        self.run_process(command,
            action="preview" if dry_run else "run", cwd=self.paths.power_benefit_update_dir,
            status="正在预览功率调整收益统计表变更..." if dry_run else "正在补齐功率调整收益统计表...",
            on_success=(lambda _: self.show_workbook_preview(workbooks, dates, revision)) if dry_run
            else (lambda _: self.show_results("任务已完成，写入及待发布数据见运行日志。", workbooks)))
