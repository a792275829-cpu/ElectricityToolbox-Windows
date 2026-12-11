from __future__ import annotations

from toolbox_ui_palette import FORM_PADDING
from toolbox_log_console import user_error_text

from . import commands

import tkinter as tk
from toolbox_choices import SettingCheckbutton
from toolbox_file_button import FileSelectButton

from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .file_dialogs import FileDialogState
from .page_support import DATE_INPUT_ERROR, add_date_row, parse_date_input
from toolbox_platform import open_path
from .runtime import TaskRegistry, ToolPaths, python_executable
from .widgets import ToolPage
from toolbox_workbook_defaults import annual_workbook


class SpotPriceUpdatePage(ToolPage):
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

        form = ttk.LabelFrame(self.content, text="更新设置", padding=FORM_PADDING)
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(1, weight=1)
        dates = add_date_row(
            form, row=0, start_variable=self.start_date, end_variable=self.end_date,
            label="更新日期",
        )

        self.station_checkbuttons = []
        file_buttons = []
        workbook_entries = []
        for row, (station, workbook, key) in enumerate((
            ("归湖", self.guihu_workbook, "spot_price_guihu"),
            ("鮀莲", self.tuolian_workbook, "spot_price_tuolian"),
            ("海风", self.haifeng_workbook, "spot_price_haifeng"),
        ), start=1):
            check = SettingCheckbutton(form, text=station, variable=self.selected_stations[station])
            check.grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
            self.station_checkbuttons.append(check)
            entry = ttk.Entry(form, textvariable=workbook, width=12)
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            workbook_entries.append(entry)
            picker = FileSelectButton(form, text=f"选择{station}工作簿",
                                      command=lambda name=station, value=workbook, field=key:
                                      self.choose_workbook(name, value, field))
            picker.grid(row=row, column=2, sticky="w", padx=(8, 0), pady=4)
            file_buttons.append(picker)
        self.guihu_button, self.tuolian_button, self.haifeng_button = file_buttons

        options = ttk.Frame(form)
        options.grid(row=5, column=0, columnspan=5, sticky="w", pady=(5, 0))
        # 并排显示，避免多占一行把页面顶出视口（超出后每次切换都要整幅重绘）
        SettingCheckbutton(options, text="覆盖非空单元格", variable=self.overwrite).pack(side="left")
        SettingCheckbutton(options, text="写入前生成时间戳备份", variable=self.create_backup).pack(
            side="left", padx=(16, 0)
        )

        mapping = self.disclosure(self.content, 1, "更新口径")
        ttk.Label(
            mapping,
            text=(
                "华能（潮州潮安）新能源有限责任公司 → 归湖；"
                "华能（汕头金平）新能源有限责任公司 → 鮀莲。\n"
                "华能广东汕头海上风电有限责任公司（广澳海风场）→ 海风。\n"
                "日前出清电价 → 日前价格 B:Y；实时出清电价 → 实时价格 B:Y。\n"
                "超出表尾时连续接续日期行并沿用格式；已有日期按覆盖设置处理。\n"
                "日前、实时逐日独立更新；缺少完整 24 点的数据跳过，详情见日志。"
            ),
            justify="left",
        ).grid(row=0, column=0, sticky="w")

        # Keep the form inside the viewport: a page taller than the canvas sends
        # every switch through Tk's clipped-canvas repaint (measured ~3x).
        self.update_button = ttk.Button(self.actions, text="抓取并更新", command=self.start_update)
        self.update_button.pack(side="left")
        ttk.Button(self.actions, text="打开工作簿目录", command=self.open_workbook_directory).pack(side="left", padx=(8, 0))
        selection = tk.StringVar(self, value="请选择要更新的场站")
        ttk.Label(self.actions, textvariable=selection, style="Muted.TLabel").pack(side="left", padx=(12, 0))

        def update_selection(*_args):
            names = [name for name, selected in self.selected_stations.items() if selected.get()]
            selection.set("待更新 " + "、".join(names) if names else "请选择要更新的场站")

        for selected in self.selected_stations.values():
            selected.trace_add("write", update_selection)
        self.register_busy_widgets(
            self.guihu_button,
            self.tuolian_button,
            self.haifeng_button,
            *self.station_checkbuttons,
            *workbook_entries,
            *options.winfo_children(),
            dates.start_entry,
            dates.end_entry,
            self.update_button,
        )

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
        try:
            start_date = parse_date_input(self.start_date.get())
            end_date = parse_date_input(self.end_date.get())
        except ValueError:
            messagebox.showerror("日期格式错误", DATE_INPUT_ERROR, parent=self)
            return
        if end_date < start_date:
            messagebox.showerror("日期范围错误", "结束日期不能早于开始日期。", parent=self)
            return
        try:
            workbooks = self.selected_workbooks()
        except ValueError as exc:
            messagebox.showerror("场站设置错误", user_error_text(exc, fallback="请检查输入后重试。"), parent=self)
            return

        if self.overwrite.get() and not self.confirm_workbook_overwrite(
            workbooks.values(), f"更新日期  {start_date} 至 {end_date}", backup=self.create_backup.get(),
        ):
            return
        self.clear_log()
        self.run_process(
            self.build_update_command(
                start_date,
                end_date,
                Path(self.guihu_workbook.get().strip()).expanduser(),
                Path(self.tuolian_workbook.get().strip()).expanduser(),
                Path(self.haifeng_workbook.get().strip()).expanduser(),
                overwrite=self.overwrite.get(),
                create_backup=self.create_backup.get(),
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
