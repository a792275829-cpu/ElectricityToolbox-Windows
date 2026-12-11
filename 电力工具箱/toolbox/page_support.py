from __future__ import annotations

import os
import re
import subprocess
import sys
import tkinter as tk
from datetime import date, timedelta
from pathlib import Path
from tkinter import messagebox, ttk

WORKSPACE = Path(__file__).resolve().parents[2]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))
from .file_rules import clearing_file_date
from toolbox_dates import DATE_INPUT_ERROR, DATE_INPUT_HINT, normalize_date_input, parse_date_input
from toolbox_date_input import DateInput, DateRangeInput
from toolbox_file_button import FileSelectButton
from toolbox_platform import open_path, window_scale


def open_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    open_path(path)


def confirm_clear_files(parent, count: int) -> bool:
    return count > 0 and messagebox.askyesno(
        "确认清空", f"从列表移除全部 {count} 个文件？", default="no", parent=parent,
    )


def show_file_list_scrollbar(listbox, parent, *, row: int):
    scrollbar = ttk.Scrollbar(parent, orient="horizontal", command=listbox.xview)
    scrollbar.grid(row=row, column=0, sticky="ew")
    scrollbar.grid_remove()

    def update(first, last):
        scrollbar.set(first, last)
        if (float(first), float(last)) == (0.0, 1.0):
            scrollbar.grid_remove()
        else:
            scrollbar.grid()

    listbox.configure(xscrollcommand=update)


def default_review_root() -> Path:
    return Path.home() / "Desktop" / "复盘"


def default_review_folder_for_date(today: date, review_root: Path | None = None) -> Path:
    root = review_root or default_review_root()
    target_day = today + timedelta(days=1)
    preferred = root / f"{target_day.month}-{target_day.day}"
    if preferred.is_dir():
        return preferred
    if root.is_dir():
        directories = [path for path in root.iterdir()
                       if path.is_dir() and path.name != "模板" and not path.name.startswith(".")]
        if directories:
            return max(directories, key=lambda path: path.stat().st_mtime)
    return preferred




DATE_ROW_GAP = 20
# 提示文字按固定宽度换行：字体更宽的机器上只会多占一行（日志面板会让出行数），
# 不会把日期行撑到比视口还宽。
DATE_HINT_WRAP = 150


def add_date_row(parent: ttk.Frame, *, row: int, start_variable: tk.StringVar,
                 end_variable: tk.StringVar, label: str = "日期范围",
                 hint: str = "", start_optional: bool = False) -> DateRangeInput:
    """Single-line 开始日期/结束日期 row starting at the path entry column.

    开始与结束横向排在同一行（``[开始] 至 [结束]``），点任一日期框弹出左右双月历，
    先点开始日期、再点结束日期；标签只占一行左列，与工作簿选择行的“标签 + 输入”结构对齐。
    """
    ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=3)
    line = ttk.Frame(parent)
    line.grid(row=row, column=1, sticky="w", pady=3)
    date_input = DateRangeInput(line, start_variable=start_variable, end_variable=end_variable,
                                start_optional=start_optional)
    date_input.pack(side="left")
    if hint:
        ttk.Label(line, text=hint, style="Muted.TLabel", wraplength=round(DATE_HINT_WRAP * window_scale(parent))).pack(
            side="left", padx=(DATE_ROW_GAP, 0))
    return date_input



def add_path_row(parent: ttk.Frame, *, row: int, label: str | tk.StringVar, variable: tk.StringVar, command, button_text: str = "浏览", entry_width: int = 20, icon: bool = True) -> ttk.Button:
    label_options = {"text": label} if isinstance(label, str) else {"textvariable": label}
    ttk.Label(parent, **label_options).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=5)
    ttk.Entry(parent, textvariable=variable, width=entry_width).grid(row=row, column=1, sticky="ew", pady=5)
    # 与 mac 版一致：路径行右侧只放一个紧凑的“+”按钮，完整说明放在悬停提示里，
    # 避免每行都占掉 100 多像素的文字按钮宽度。
    button_class = FileSelectButton if icon else ttk.Button
    button = button_class(parent, text=button_text, command=command)
    button.grid(row=row, column=2, padx=(8, 0), pady=5, sticky="w")
    parent.columnconfigure(1, weight=1)
    return button
