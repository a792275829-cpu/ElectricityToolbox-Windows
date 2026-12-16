from __future__ import annotations

from toolbox_log_console import user_error_text

from . import commands

import tkinter as tk

from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .file_dialogs import FileDialogState
from .page_support import parse_date_input
from .ui.form import validate_rows
from .ui.tokens import CARD_PAD, px, wrap_to_width
from toolbox_platform import open_path
from .runtime import TaskRegistry, ToolPaths, python_executable
from .workbook_ui import WorkbookUpdatePage
from toolbox_workbook_defaults import annual_workbook


class SpotPriceUpdatePage(WorkbookUpdatePage):
    tool_id = 'spot-price'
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
            title="现货价格分析表更新",
            actions_below_content=True,
        )
        self.paths = paths
        self.file_dialogs = FileDialogState(paths.file_dialog_settings)
        current_date = today or date.today()
        self.start_date = tk.StringVar(
            master=self, value=(current_date - timedelta(days=1)).isoformat()
        )
        self.end_date = tk.StringVar(master=self, value=current_date.isoformat())
        self.guihu_workbook = tk.StringVar(
            master=self, value=str(annual_workbook("spot_price_guihu", today=current_date, settings=self.file_dialogs)),
        )
        self.tuolian_workbook = tk.StringVar(
            master=self, value=str(annual_workbook("spot_price_tuolian", today=current_date, settings=self.file_dialogs)),
        )
        self.haifeng_workbook = tk.StringVar(
            master=self, value=str(annual_workbook("spot_price_haifeng", today=current_date, settings=self.file_dialogs)),
        )
        self.station_workbooks = {
            "归湖": self.guihu_workbook,
            "鮀莲": self.tuolian_workbook,
            "海风": self.haifeng_workbook,
        }
        self.selected_stations = {
            label: tk.BooleanVar(master=self, value=False) for label in self.station_workbooks
        }
        self.overwrite = tk.BooleanVar(master=self, value=True)
        self.create_backup = tk.BooleanVar(master=self, value=False)

        self.build_update_form("更新日期")
        self.add_station_targets(
            (name, self.selected_stations[name], value,
             lambda n=name, v=value, k=key: self.choose_workbook(n, v, k))
            for name, value, key in (
                ("归湖", self.guihu_workbook, "spot_price_guihu"),
                ("鮀莲", self.tuolian_workbook, "spot_price_tuolian"),
                ("海风", self.haifeng_workbook, "spot_price_haifeng"),
            )
        )
        self.guihu_button, self.tuolian_button, self.haifeng_button = self.station_file_buttons
        self.add_write_options(
            rules_text=(
                "华能（潮州潮安）新能源有限责任公司 → 归湖；"
                "华能（汕头金平）新能源有限责任公司 → 鮀莲。\n"
                "华能广东汕头海上风电有限责任公司（广澳海风场）→ 海风。\n"
                "日前出清电价 → 日前价格 B:Y；实时出清电价 → 实时价格 B:Y。\n"
                "超出表尾时连续接续日期行并沿用格式；已有日期按覆盖设置处理。\n"
                "日前、实时逐日独立更新；缺少完整 24 点的数据跳过，详情见日志。"
            ),
        )
        self.add_update_actions()

    def open_workbook_directory(self) -> None:
        try:
            directories = dict.fromkeys(path.parent for path in self.selected_workbooks().values())
            if not directories:
                messagebox.showinfo("未选择场站", "请先选择场站和对应工作簿。", parent=self)
                return
            for directory in directories:
                open_path(directory)
        except (OSError, ValueError):
            messagebox.showerror("无法打开目录", "请检查场站对应的工作簿路径和目录权限。", parent=self)

    def choose_workbook(self, label: str, variable: tk.StringVar, key: str) -> None:
        selected = filedialog.askopenfilename(
            title=f"选择{label}现货价格分析工作簿",
            initialdir=str(self.file_dialogs.initial_directory(key, variable.get())),
            filetypes=[("Excel 文件", "*.xlsx"), ("所有文件", "*.*")],
            parent=self,
        )
        if selected:
            variable.set(selected)
            self.file_dialogs.remember_file(key, selected)

    def build_update_command(
        self,
        start_date: date,
        end_date: date,
        guihu_workbook: Path,
        tuolian_workbook: Path,
        haifeng_workbook: Path | None = None,
        *,
        overwrite: bool,
        create_backup: bool,
        selected_stations: tuple[str, ...] | None = None,
    ) -> list[str]:
        selected = selected_stations if selected_stations is not None else tuple(
            label for label, variable in self.selected_stations.items() if variable.get()
        )
        return commands.spot_price(self.paths, start_date, end_date,
            {"归湖": guihu_workbook, "鮀莲": tuolian_workbook,
             "海风": haifeng_workbook or annual_workbook("spot_price_haifeng", settings=self.file_dialogs)},
            overwrite=overwrite, create_backup=create_backup, selected=selected)

    def selected_workbooks(self) -> dict[str, Path]:
        workbooks: dict[str, Path] = {}
        for label, selected in self.selected_stations.items():
            if not selected.get():
                continue
            workbook = Path(self.station_workbooks[label].get().strip()).expanduser()
            if not workbook.is_file():
                raise ValueError(f"请选择有效的{label}工作簿：\n{workbook}")
            workbooks[label] = workbook
        if not workbooks:
            raise ValueError("请至少选择一个更新场站。")
        if len({path.resolve() for path in workbooks.values()}) != len(workbooks):
            raise ValueError("已选场站不能选择同一个工作簿。")
        return workbooks

    def start_update(self) -> None:
        if self.busy or self._source_task_running():
            return
        if not validate_rows(self.dates, *self.station_file_buttons):
            return
        start_date, end_date = parse_date_input(self.start_date.get()), parse_date_input(self.end_date.get())
        try:
            workbooks = self.selected_workbooks()
        except ValueError as exc:
            messagebox.showerror("场站设置错误", user_error_text(exc, fallback="请检查输入后重试。"), parent=self)
            return

        overwrite, backup = self.overwrite.get(), self.create_backup.get()
        scope = f"更新日期  {start_date} 至 {end_date}\n场站  {'、'.join(workbooks)}（日前、实时）"
        confirm = self.confirm_workbook_overwrite if overwrite else self.confirm_workbook_write
        options = {} if overwrite else {"overwrite": False}
        if not confirm(workbooks.values(), scope, backup=backup, **options):
            return
        self.clear_log()
        self.run_process(
            self.build_update_command(
                start_date,
                end_date,
                Path(self.guihu_workbook.get().strip()).expanduser(),
                Path(self.tuolian_workbook.get().strip()).expanduser(),
                Path(self.haifeng_workbook.get().strip()).expanduser(),
                overwrite=overwrite,
                create_backup=backup,
                selected_stations=tuple(workbooks),
            ),
            action='run', cwd=self.paths.spot_price_update_dir,
            status="正在抓取并更新现货价格工作簿...",
            on_success=lambda _code: self.show_results(
                f"{'、'.join(workbooks)}处理完成。回读和跳过明细见运行日志。", workbooks.values()),
        )

    def start_login(self) -> None:
        self.run_process(
            [python_executable(), str(self.paths.spot_price_update), "--login", "--headed"],
            action='login', cwd=self.paths.spot_price_update_dir,
            status="正在打开现货价格登录窗口...",
        )
