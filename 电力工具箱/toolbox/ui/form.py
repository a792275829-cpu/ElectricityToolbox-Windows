from __future__ import annotations

import os
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from toolbox_choices import SegmentedGroup, SettingCheckbutton
from toolbox_date_input import DateInput, DateRangeInput
from toolbox_dates import DATE_INPUT_ERROR, parse_date_input
from toolbox_file_button import FileSelectButton

from .path_chip import PathChip
from .tokens import CARD_PAD, CTRL_H, FORM_LABEL_W, SP_1, SP_2, SP_3, px, wrap_to_width


class FormCard(ttk.Frame):
    """Frameless pure-white form section preserving FormCard grid contracts."""

    def __init__(self, parent, *, text="", style="FormSection.TFrame", show_header=False):
        super().__init__(parent, padding=(0, px(parent, SP_1)), style="FormSection.TFrame")
        self._title_text = text
        self.columnconfigure(0, minsize=px(self, FORM_LABEL_W))
        self.columnconfigure(1, weight=1)
        if show_header and text:
            ttk.Label(self, text=text, style="FormSection.TLabel").grid(
                row=0, column=0, columnspan=3, sticky="w", pady=(0, px(self, SP_2))
            )


class FormRow:
    def __init__(self, parent, row, label, *, required=False, hint=""):
        self.fields = ()
        self._validator = None
        self._error = tk.StringVar(parent)
        self._hint = hint
        self._required = bool(required)
        self._visible = True
        self._extra_widgets: list[tk.Widget] = []
        parent.columnconfigure(0, minsize=px(parent, FORM_LABEL_W))
        parent.columnconfigure(1, weight=1)
        self.label_widget = None
        if label is not None:
            label_options = {"textvariable": label} if isinstance(label, tk.StringVar) else {"text": label}
            self.label_widget = ttk.Label(
                parent, **label_options, justify="left",
                wraplength=px(parent, FORM_LABEL_W - SP_2 * 2),
                style="FormLabel.TLabel",
            )
            self.label_widget.grid(row=row, column=0, sticky="nw", pady=px(parent, 6))
        self.required_mark = None
        if label is not None:
            self.required_mark = ttk.Label(parent, text="*", style="FormRequired.TLabel")
            self.required_mark.grid(
                row=row, column=0, sticky="ne", padx=(0, px(parent, SP_1)), pady=px(parent, 6))
            self.set_required(required)
        self.body = ttk.Frame(parent, style="FormSection.TFrame")
        self.body.grid(row=row, column=1, sticky="ew", pady=px(parent, SP_1))
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(0, minsize=px(parent, CTRL_H))
        self.message = ttk.Label(self.body, justify="left", style="FormError.TLabel")
        self.message.grid(row=1, column=0, sticky="ew", pady=(px(parent, SP_1), 0))
        self.message.grid_remove()
        wrap_to_width(self.message, self.body)
        if isinstance(hint, tk.StringVar):
            self._watch(hint, self._update_message)
        self._update_message()

    def attach_extra(self, widget: tk.Widget) -> None:
        self._extra_widgets.append(widget)
        if not self._visible:
            widget.grid_remove()

    def set_visible(self, visible: bool) -> None:
        self._visible = bool(visible)
        if visible:
            if self.label_widget is not None:
                self.label_widget.grid()
            if self.required_mark is not None and self._required:
                self.required_mark.grid()
            self.body.grid()
            for widget in self._extra_widgets:
                widget.grid()
        else:
            if self.label_widget is not None:
                self.label_widget.grid_remove()
            if self.required_mark is not None:
                self.required_mark.grid_remove()
            self.body.grid_remove()
            for widget in self._extra_widgets:
                widget.grid_remove()
            if self._error.get():
                self.set_error("")

    def _watch(self, variable, callback):
        token = variable.trace_add("write", callback)
        self.body.bind("<Destroy>", lambda _event: variable.trace_remove("write", token), add="+")

    def set_required(self, required):
        self._required = bool(required)
        if self.required_mark is not None:
            if required and self._visible:
                self.required_mark.grid()
            else:
                self.required_mark.grid_remove()

    def bind_fields(self, fields, variables, validator):
        self.fields = tuple(fields)
        self._validator = validator
        for field in self.fields:
            field.bind("<FocusOut>", lambda _event: self.validate(), add="+")
        for variable in variables:
            self._watch(variable, lambda *_args: self.validate() if self._error.get() else None)

    def _update_message(self, *_args):
        error = self._error.get()
        hint = self._hint.get() if isinstance(self._hint, tk.StringVar) else self._hint
        text = error or hint
        self.message.configure(text=text, style="FormError.TLabel" if error else "FormSubtle.TLabel")
        if text:
            self.message.grid()
        else:
            self.message.grid_remove()

    def set_error(self, message, field=None):
        self._error.set(message or "")
        for entry in self.fields:
            entry.state(["invalid" if message and (field is None or entry is field) else "!invalid"])
        self._update_message()

    def reject(self, message):
        field = self.fields[0]
        self.set_error(message, field)
        self.focus(field)

    def validate(self):
        if not self._visible or self._validator is None or all(field.instate(("disabled",)) for field in self.fields):
            return None
        field, message = self._validator()
        self.set_error(message, field)
        return field if message else None

    def focus(self, field):
        ancestor = self.body.master
        while ancestor is not None:
            expand = getattr(ancestor, "ensure_expanded", None)
            if callable(expand):
                expand()
            ancestor = getattr(ancestor, "master", None)
        field.focus_set()
        viewport = getattr(field.winfo_toplevel(), "page_viewport", None)
        if viewport is not None and viewport._contains(self.body):
            def reveal():
                if self.body.winfo_viewable():
                    viewport.refresh()
                    viewport.reveal(self.body)
            self.body.after_idle(reveal)


def validate_rows(*controls):
    first = None
    for control in controls:
        row = control.form_row
        field = row.validate()
        if field is not None and first is None:
            first = row, field
    if first is not None:
        row, field = first
        row.focus(field)
    return first is None


def readonly_row(parent, *, row, label, variable, hint="", action_text="", action_command=None):
    form = FormRow(parent, row, label, hint=hint)
    entry = ttk.Entry(form.body, textvariable=variable, state="readonly", width=1)
    entry.grid(row=0, column=0, sticky="ew")
    if action_command is not None:
        ttk.Button(parent, text=action_text, command=action_command).grid(
            row=row, column=2, sticky="nw", padx=(px(parent, SP_2), 0), pady=px(parent, SP_1))
    return entry


def segmented_row(parent, *, row, label, variable, choices, hint=""):
    form = FormRow(parent, row, label, hint=hint)
    group = SegmentedGroup(form.body, variable=variable, choices=choices)
    group.grid(row=0, column=0, sticky="w")
    return group


def combobox_row(parent, *, row, label, variable, values, required=False, hint=""):
    form = FormRow(parent, row, label, required=required, hint=hint)
    combo = ttk.Combobox(form.body, textvariable=variable, values=values, state="readonly", width=12)
    combo.grid(row=0, column=0, sticky="ew")
    return combo


def options_row(parent, *, row, label, options, hint=""):
    form = FormRow(parent, row, label, hint=hint)
    controls = ttk.Frame(form.body, style="Panel.TFrame")
    controls.grid(row=0, column=0, sticky="ew")
    buttons = []
    for text, variable in options:
        button = SettingCheckbutton(controls, text=text, variable=variable)
        button.pack(anchor="w")
        buttons.append(button)
    return buttons


def date_range_row(parent, *, row, start_variable, end_variable, label, hint, start_optional):
    field_row = FormRow(parent, row, label, required=True, hint=hint)
    dates = DateRangeInput(field_row.body, start_variable=start_variable, end_variable=end_variable,
                           start_optional=start_optional)
    dates.grid(row=0, column=0, sticky="w")

    start_mark = ttk.Label(dates, text="*", style="FormRequired.TLabel")

    def require_start(required):
        dates.start_optional = not required
        if required:
            start_mark.grid(row=0, column=0, sticky="w", padx=(px(parent, SP_1), 0))
            dates.start_entry.grid_configure(padx=(px(parent, SP_3), 0))
        else:
            start_mark.grid_remove()
            dates.start_entry.grid_configure(padx=0)
        if field_row._error.get():
            field_row.validate()

    dates.require_start = require_start

    def validate():
        start = None
        if not dates.start_optional or start_variable.get().strip():
            try:
                start = parse_date_input(start_variable.get())
            except ValueError:
                return dates.start_entry, f"检查开始日期。{DATE_INPUT_ERROR}"
        try:
            end = parse_date_input(end_variable.get())
        except ValueError:
            return dates.end_entry, f"检查结束日期。{DATE_INPUT_ERROR}"
        if start is not None and start > end:
            return dates.end_entry, "结束日期不能早于开始日期。"
        return None, None

    field_row.bind_fields((dates.start_entry, dates.end_entry), (start_variable, end_variable), validate)
    dates.form_row = field_row
    return dates


def date_row(parent, *, row, label, variable, width=16, hint=""):
    field_row = FormRow(parent, row, label, required=True, hint=hint)
    date_input = DateInput(field_row.body, textvariable=variable, width=width)
    date_input.grid(row=0, column=0, sticky="w")

    def validate():
        if not variable.get().strip():
            return date_input.entry, f"请选择{label}。"
        try:
            parse_date_input(variable.get())
        except ValueError:
            return date_input.entry, DATE_INPUT_ERROR
        return None, None

    field_row.bind_fields((date_input.entry,), (variable,), validate)
    date_input.form_row = field_row
    return date_input


def path_row(parent, *, row, label, variable, command, button_text, entry_width, icon,
             required=False, kind="file", writable=False, allow_new=False, enabled=None, resolve=None,
             hint="", extra_action=None):
    field_row = FormRow(parent, row, label, required=required, hint=hint)
    entry = ttk.Entry(field_row.body, textvariable=variable, width=entry_width)
    entry.grid(row=0, column=0, sticky="ew")
    button_type = FileSelectButton if icon else ttk.Button
    action_parent = parent
    if extra_action is not None:
        action_parent = ttk.Frame(parent, style="Panel.TFrame")
        action_parent.grid(row=row, column=2, padx=(px(parent, SP_2), 0), pady=px(parent, SP_1), sticky="nw")
    button = button_type(action_parent, text=button_text, command=command)
    if extra_action is None:
        button.grid(row=row, column=2, padx=(px(parent, SP_2), 0), pady=px(parent, SP_1), sticky="nw")
        field_row.attach_extra(button)
    else:
        button.pack(side="left")
        text, callback = extra_action
        button.extra_action = ttk.Button(action_parent, text=text, command=callback)
        button.extra_action.pack(side="left", padx=(px(parent, SP_1), 0))
        field_row.attach_extra(action_parent)
    button.form_row = field_row

    def validate():
        if enabled is not None and not enabled.get():
            return None, None
        value = variable.get().strip()
        if not value:
            return entry, ("请选择文件夹。" if kind == "dir" else "请选择文件。") if required else None
        try:
            path = resolve(value) if resolve is not None else Path(value).expanduser()
            exists = path.exists()
            if exists or not allow_new:
                correct_kind = path.is_dir() if kind == "dir" else path.is_file()
                if not correct_kind:
                    return entry, "请选择有效的文件夹。" if kind == "dir" else "请选择有效的文件。"
            check_write = writable() if callable(writable) else writable
            if check_write:
                target = path
                while not target.exists() and target != target.parent:
                    target = target.parent
                if (not exists and not target.is_dir()) or not os.access(target, os.W_OK):
                    return entry, "该位置不可写，请检查文件或目录权限。"
        except (OSError, RuntimeError, ValueError):
            return entry, "无法访问该路径，请检查路径和权限。"
        return None, None

    field_row.bind_fields((entry,), (variable,), validate)
    if enabled is not None:
        field_row._watch(enabled, lambda *_args: field_row.validate() if not enabled.get() else None)
    return button


def path_chip_row(parent, *, row, label, variable, command, required=False, kind="file",
                  writable=False, allow_new=False, enabled=None, resolve=None, hint="",
                  placeholder="", extra_action=None):
    field_row = FormRow(parent, row, label, required=required, hint=hint)
    chip = PathChip(
        field_row.body,
        variable=variable,
        command=command,
        kind=kind,
        placeholder=placeholder,
        resolve=resolve,
        allow_new=allow_new,
        extra_action=extra_action,
    )
    chip.grid(row=0, column=0, sticky="ew")
    chip.form_row = field_row

    def validate():
        if enabled is not None and not enabled.get():
            return None, None
        value = variable.get().strip()
        if not value:
            return chip, ("请选择文件夹。" if kind == "dir" else "请选择文件。") if required else None
        try:
            path = resolve(value) if resolve is not None else Path(value).expanduser()
            exists = path.exists()
            if exists or not allow_new:
                correct_kind = path.is_dir() if kind == "dir" else path.is_file()
                if not correct_kind:
                    return chip, "请选择有效的文件夹。" if kind == "dir" else "请选择有效的文件。"
            check_write = writable() if callable(writable) else writable
            if check_write:
                target = path
                while not target.exists() and target != target.parent:
                    target = target.parent
                if (not exists and not target.is_dir()) or not os.access(target, os.W_OK):
                    return chip, "该位置不可写，请检查文件或目录权限。"
        except (OSError, RuntimeError, ValueError):
            return chip, "无法访问该路径，请检查路径和权限。"
        return None, None

    field_row.bind_fields((chip,), (variable,), validate)
    if enabled is not None:
        field_row._watch(enabled, lambda *_args: field_row.validate() if not enabled.get() else None)
    return chip
