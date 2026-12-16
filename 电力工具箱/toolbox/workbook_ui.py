"""Shared Tk interactions for workbook updates. Commands remain page-specific."""
from __future__ import annotations

import re
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from toolbox_choices import OptionCheckbutton, SettingCheckbutton
from toolbox_platform import open_path

from .ui.collapsible_summary import ConfigSummaryRow
from .ui.form import FormCard, FormRow, options_row
from .ui.preview import PreviewCard
from .ui.tokens import CARD_GAP, SP_1, SP_2, SP_3, px, wrap_to_width
from .page_support import add_date_row, add_path_chip_row
from .widgets import ToolPage


class WorkbookUpdatePage(ToolPage):
    def build_update_form(self, date_label: str, *, start_optional=False, hint="") -> None:
        self.form = FormCard(self.content, text="更新设置")
        self.form.grid(row=0, column=0, sticky="ew")
        self.form.columnconfigure(1, weight=1)
        self.dates = add_date_row(
            self.form, row=0, label=date_label, start_variable=self.start_date,
            end_variable=self.end_date, start_optional=start_optional, hint=hint,
        )
        self.register_busy_widgets(self.dates.start_entry, self.dates.end_entry)
        self._station_choices = {}
        self._station_paths = []
        self.preview_card = None
        self.directory_button = None
        self.options_summary = None

    def add_workbook_target(self) -> None:
        self.workbook_button = add_path_chip_row(
            self.form, row=2, label="目标工作簿", variable=self.workbook,
            command=self.choose_workbook, required=True, placeholder="点击选择目标工作簿…",
        )
        self.register_busy_widgets(self.workbook_button)

    def add_station_targets(self, rows) -> None:
        rows = list(rows)
        self.station_checkbuttons = []
        self.station_file_buttons = []
        station_row = FormRow(self.form, 1, "目标场站", required=True)
        pill_bar = ttk.Frame(station_row.body, style="FormSection.TFrame")
        pill_bar.grid(row=0, column=0, sticky="w")
        for index, (station, selected, path, choose) in enumerate(rows):
            self._station_choices[station] = selected
            check = OptionCheckbutton(pill_bar, text=station, variable=selected)
            check.pack(side="left", padx=(px(self, SP_2) if index else 0, 0))
            self.station_checkbuttons.append(check)
            self.register_busy_widgets(check)
        self.selection_hint = ttk.Label(station_row.body, style="FormSubtle.TLabel")
        self.selection_hint.grid(row=1, column=0, sticky="w", pady=(px(self, SP_1), 0))
        for row_index, (station, selected, path, choose) in enumerate(rows, start=2):
            picker = add_path_chip_row(
                self.form, row=row_index, label=f"{station}工作簿", variable=path,
                command=choose, required=True, enabled=selected,
                placeholder=f"点击选择{station}工作簿…",
            )
            self.station_file_buttons.append(picker)
            self._station_paths.append(path)
            self.register_busy_widgets(picker)

    def add_write_options(self, *, rules_text: str = "") -> None:
        def summarize():
            parts = [
                "覆盖非空单元格" if self.overwrite.get() else "仅填空白单元格",
                "写入前生成备份" if self.create_backup.get() else "不生成备份",
            ]
            if rules_text:
                parts.append("更新口径")
            return " · ".join(parts)

        self.options_summary = ConfigSummaryRow(
            self.content,
            summary_fn=summarize,
            watch=(self.overwrite, self.create_backup),
            relayout=self.refresh_viewport,
        )
        self.options_summary.grid(row=1, column=0, sticky="ew", pady=(px(self, SP_2), 0))
        self.overwrite_check, self.backup_check = options_row(
            self.options_summary.content,
            row=0,
            label="写入设置",
            options=(("覆盖非空单元格", self.overwrite), ("写入前生成时间戳备份", self.create_backup)),
        )
        self.register_busy_widgets(self.overwrite_check, self.backup_check)
        self.mapping_labels = []
        if rules_text:
            rule_row = FormRow(self.options_summary.content, 1, "更新口径")
            rules = ttk.Frame(rule_row.body, style="FormSection.TFrame")
            rules.grid(row=0, column=0, sticky="ew")
            rules.columnconfigure(0, weight=1)
            for line in rules_text.splitlines():
                label = ttk.Label(rules, text=line, style="FormSubtle.TLabel", justify="left")
                label.grid(row=len(self.mapping_labels), column=0, sticky="ew")
                wrap_to_width(label, rules)
                self.mapping_labels.append(label)

    def add_update_actions(self, *, preview=False) -> None:
        secondary = []
        self.preview_button = None
        if preview:
            self.preview_button = ttk.Button(self.actions, text="预览更新",
                                              command=lambda: self.start_update(dry_run=True))
            secondary.append(self.preview_button)
            self.register_busy_widgets(self.preview_button)
            self.preview_card = PreviewCard(
                self.content,
                text="更新预览",
                headings=("目标工作簿/表", "日期", "拟写入区域/摘要"),
                relayout=self.refresh_viewport,
            )
            self.preview_card.grid(row=self.content.grid_size()[1], column=0, sticky="ew",
                                   pady=(px(self, CARD_GAP), 0))
            self.preview_card.grid_remove()
            self._preview_revision = 0
            paths = self._station_paths or [self.workbook]
            for variable in (self.start_date, self.end_date, self.overwrite, self.create_backup,
                             *paths, *self._station_choices.values()):
                self.preview_card.bind("<Destroy>", self._watch_preview(variable), add="+")
        self.update_button = ttk.Button(self.actions, text="开始更新", command=self.start_update)
        self.place_page_actions(self.update_button, *secondary)
        self.register_busy_widgets(self.update_button)
        for variable in self._station_choices.values():
            self.dates.form_row._watch(variable, self._sync_station_selection)
        self._sync_station_selection()

    def _watch_preview(self, variable):
        token = variable.trace_add("write", self._invalidate_workbook_preview)
        return lambda _event: variable.trace_remove("write", token)

    def _invalidate_workbook_preview(self, *_args):
        self._preview_revision += 1
        self.preview_card.invalidate()

    def show_workbook_preview(self, workbooks, dates, revision):
        if revision != self._preview_revision:
            self.preview_card.grid()
            self.preview_card.invalidate()
            return
        rows = []
        lines = []
        written = skipped = unpublished = 0
        for line in self.log_console.contents().splitlines():
            if "预览" not in line:
                continue
            lines.append(line)
            market = re.search(r"基准日期 (\d{4}-\d{2}-\d{2}) 预览完成，预计写入 (\d+) 格，跳过 (\d+) 格", line)
            power = re.search(r"预览（不写入）(.+?)：预计写入 (\d+) 格，未发布 (\d+) 格", line)
            if market:
                day, count, omitted = market.groups()
                written += int(count)
                skipped += int(omitted)
                rows.append((workbooks[0].name, day, f"拟写入 {count} 格 · 跳过 {omitted} 格"))
            elif power:
                workbook, count, omitted = power.groups()
                written += int(count)
                unpublished += int(omitted)
                sheets = line[power.end():].lstrip("。").strip()
                rows.append((workbook, dates, f"拟写入 {count} 格 · 未发布 {omitted} 格 {sheets}".rstrip()))
        if rows:
            summary = f"预览完成 · 拟写入 {written} 格"
            if skipped:
                summary += f" · 跳过 {skipped} 格"
            if unpublished:
                summary += f" · 未发布 {unpublished} 格"
            self.preview_card.show(summary, rows)
        else:
            lines = lines or [f"目标 {path.name} · {dates}" for path in workbooks]
            self.preview_card.show("预览完成 · 完整明细见日志", ((line,) for line in lines), single_column=True)
        self.show_results("预览完成，未写入工作簿。")

    def station_date_hint(self) -> str:
        return ""

    def _sync_station_selection(self, *_args) -> None:
        if not self._station_choices:
            return
        selected = [name for name, checked in self._station_choices.items() if checked.get()]
        message = "已选：" + "、".join(selected) if selected else "请先勾选至少一个要更新的场站"
        self.selection_hint.configure(text="  ·  ".join(filter(None, (message, self.station_date_hint()))),
                                      style="FormSubtle.TLabel" if selected else "FormWarning.TLabel")
        self.ready_summary.set("" if selected else "请先勾选目标场站")
        for name, picker in zip(self._station_choices, self.station_file_buttons):
            checked = bool(self._station_choices[name].get())
            picker.form_row.set_visible(checked)
            state_spec = ["!disabled"] if checked and not self.busy else ["disabled"]
            picker.state(state_spec)
            if not checked:
                picker.form_row.set_error(None)
        for button in (self.preview_button, self.update_button, self.directory_button):
            if button is not None:
                button.configure(state="normal" if selected and not self.busy else "disabled")
        self.refresh_viewport()

    def set_busy(self, busy: bool, status: str = "") -> None:
        super().set_busy(busy, status)
        self._sync_station_selection()

    def open_workbook_directory(self) -> None:
        path = self.workbook.get().strip()
        try:
            if not path or not Path(path).expanduser().parent.is_dir():
                raise ValueError
            open_path(Path(path).expanduser().parent)
        except (OSError, ValueError):
            messagebox.showerror("无法打开目录", "请检查工作簿路径和目录权限。", parent=self)
