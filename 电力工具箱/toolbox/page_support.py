from __future__ import annotations

import os
import re
import subprocess
import sys
import tkinter as tk
from datetime import date, timedelta
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Literal, Sequence

WORKSPACE = Path(__file__).resolve().parents[2]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))
from .file_rules import clearing_file_date
from toolbox_dates import DATE_INPUT_ERROR, DATE_INPUT_HINT, normalize_date_input, parse_date_input
from toolbox_date_input import DateInput, DateRangeInput
from toolbox_platform import open_path, windows_high_contrast
from toolbox_ui_palette import ACCENT, WARNING, WARNING_BG, INFO_BG

from .ui.file_list import compact_table
from .ui.form import FormRow, date_range_row, path_chip_row, path_row
from .ui.tokens import CARD_PAD, SP_1, SP_2, SP_3, px


def open_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    open_path(path)


def confirm_clear_files(parent, count: int) -> bool:
    return count > 0 and messagebox.askyesno(
        "确认清空", f"从列表移除全部 {count} 个文件？", default="no", parent=parent,
    )


def confirm_submission(parent, title: str, submit_text: str, details, targets=(), *,
                       risk_level: Literal["warning", "info"] = "warning",
                       summary_rows: Sequence[tuple[str, str]] | None = None) -> bool:
    if getattr(parent, "_submission_review_open", False):
        return False
    parent._submission_review_open = True
    previous = parent.focus_get()
    window = tk.Toplevel(parent)
    window.withdraw()
    width = px(window, 540)
    window.title(title)
    owner = parent.winfo_toplevel()
    window.transient(owner)
    body = ttk.Frame(window, padding=px(window, CARD_PAD), style="Workspace.TFrame")
    body.pack(fill="both", expand=True)
    banner = ("⚠ 请核对操作范围及目标，本次操作可能覆盖已有数据。" if risk_level == "warning"
              else "请核对本次操作的范围及目标。")
    banner_wrap = ttk.Frame(body, style=f"{'Warning' if risk_level == 'warning' else 'Info'}.Result.TFrame")
    banner_wrap.pack(fill="x", pady=(0, px(window, SP_3)))
    if not windows_high_contrast():
        accent_color = WARNING if risk_level == "warning" else ACCENT
        tk.Frame(banner_wrap, width=px(window, 3), background=accent_color).pack(side="left", fill="y")
    label = ttk.Label(banner_wrap, text=banner, style=f"RiskBanner.{risk_level.title()}.TLabel")
    label.pack(side="left", fill="x", expand=True)
    label.configure(wraplength=width - px(window, 2 * (CARD_PAD + SP_3) + 6))
    summary = ttk.Frame(body, style="Workspace.TFrame")
    summary.pack(fill="x")
    if summary_rows is None:
        pairs, notes = [], []
        for detail in details:
            parts = re.split(r"：| {2,}", str(detail), maxsplit=1)
            if len(parts) == 2:
                pairs.append(tuple(parts))
            else:
                notes.append(detail)
    else:
        pairs, notes = summary_rows, details
    for index, (key, value) in enumerate(pairs):
        form = FormRow(summary, index, key)
        value_label = ttk.Label(form.body, text=value, justify="left", style="FormLabel.TLabel")
        value_label.grid(row=0, column=0, sticky="ew")
        value_label.configure(wraplength=width - px(window, 2 * CARD_PAD + 124))
    for note in notes:
        note_label = ttk.Label(body, text=note, justify="left")
        note_label.pack(fill="x", pady=(px(window, SP_1), 0))
        note_label.configure(wraplength=width - px(window, 2 * CARD_PAD))
    target_rows = []
    ranges = False
    for target in targets:
        if isinstance(target, tuple):
            ranges = True
            target_rows.append(target)
        else:
            path = Path(target)
            target_rows.append((path.name, str(path.parent)))
    if target_rows:
        files = ttk.Frame(body)
        count = f"涉及写入区域（{len(target_rows)} 项）" if ranges else f"涉及目标文件（{len(target_rows)} 个）"
        ttk.Label(body, text=count).pack(anchor="w", pady=(px(window, SP_2), 0))
        files.pack(fill="both", expand=True)
        listing = compact_table(files, (("name", "配置" if ranges else "文件名", 180, True, "w"),
                                        ("folder", "写入范围" if ranges else "所在目录", 220, True, "w")),
                                height=min(6, len(target_rows)))
        selected_path = tk.StringVar(window)
        path_label = ttk.Entry(body, textvariable=selected_path, state="readonly", width=1)
        path_label.pack(fill="x", pady=(px(window, SP_1), 0))
        for index, row in enumerate(target_rows):
            listing.insert("", "end", iid=str(index), values=row)

        def reveal_target(_event):
            selected = listing.selection()
            selected_path.set("  ·  ".join(target_rows[int(selected[0])]) if selected else "")
            path_label.xview_moveto(0)

        listing.bind("<<TreeviewSelect>>", reveal_target)
    accepted = False

    def accept():
        nonlocal accepted
        accepted = True
        window.destroy()

    actions = ttk.Frame(body, style="Workspace.TFrame")
    actions.pack(fill="x", pady=(px(window, SP_3), 0))
    back = ttk.Button(actions, text="返回修改", command=window.destroy)
    back.pack(side="left")
    submit = ttk.Button(actions, text=submit_text, style="WorkspacePrimary.TButton", command=accept)
    submit.pack(side="right")
    window.bind("<Escape>", lambda _event: window.destroy())
    for widget in (back, submit, window):
        for key in ("<Return>", "<KP_Enter>"):
            widget.bind(key, lambda _event: "break")
    try:
        window.minsize(px(window, 520), 1)
        window.update_idletasks()
        height = window.winfo_reqheight()
        x = max(owner.winfo_vrootx(), owner.winfo_rootx() + (owner.winfo_width() - width) // 2)
        y = max(owner.winfo_vrooty(), owner.winfo_rooty() + (owner.winfo_height() - height) // 2)
        window.geometry(f"{width}x{height}{x:+d}{y:+d}")
        window.deiconify()
        if not window.winfo_viewable():
            window.wait_visibility()
        window.grab_set()
        window.update_idletasks()
        back.focus_force()
        parent.wait_window(window)
    finally:
        parent._submission_review_open = False
        if previous is not None and previous.winfo_exists() and previous.winfo_viewable():
            previous.focus_set()
    return accepted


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




def add_date_row(parent: ttk.Frame, *, row: int, start_variable: tk.StringVar,
                 end_variable: tk.StringVar, label: str = "日期范围",
                 hint: str | tk.StringVar = "", start_optional: bool = False) -> DateRangeInput:
    return date_range_row(parent, row=row, start_variable=start_variable, end_variable=end_variable,
                          label=label, hint=hint, start_optional=start_optional)


def add_path_row(parent: ttk.Frame, *, row: int, label: str | tk.StringVar, variable: tk.StringVar,
                 command, button_text: str = "选择文件", entry_width: int = 20, icon: bool = True,
                 required: bool = False, kind: str = "file", writable: bool = False,
                 allow_new: bool = False, enabled: tk.BooleanVar | None = None, resolve=None,
                 hint="", extra_action=None) -> ttk.Button:
    return path_row(parent, row=row, label=label, variable=variable, command=command,
                    button_text=button_text, entry_width=entry_width, icon=icon, required=required,
                    kind=kind, writable=writable, allow_new=allow_new, enabled=enabled, resolve=resolve,
                    hint=hint, extra_action=extra_action)


def add_path_chip_row(parent: ttk.Frame, *, row: int, label: str | tk.StringVar, variable: tk.StringVar,
                      command, required: bool = False, kind: str = "file", writable: bool = False,
                      allow_new: bool = False, enabled: tk.BooleanVar | None = None, resolve=None,
                      hint="", placeholder="", extra_action=None):
    return path_chip_row(parent, row=row, label=label, variable=variable, command=command,
                         required=required, kind=kind, writable=writable, allow_new=allow_new,
                         enabled=enabled, resolve=resolve, hint=hint, placeholder=placeholder,
                         extra_action=extra_action)
