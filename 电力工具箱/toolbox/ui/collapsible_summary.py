"""Single-line collapsible summary row for low-frequency settings."""
from __future__ import annotations

import tkinter as tk
from collections.abc import Callable, Iterable
from tkinter import ttk

from .tokens import SP_1, SP_2, SP_3, px, wrap_to_width


class ConfigSummaryRow(ttk.Frame):
    """Fold rarely changed options into one quiet clickable summary line."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        summary_fn: Callable[[], str],
        watch: Iterable[tk.Variable] = (),
        warning_fn: Callable[[], bool] | None = None,
        relayout: Callable[[], None] | None = None,
        expand_text: str = "更改 ▾",
        collapse_text: str = "收起 ▴",
        expanded: bool = False,
        divider: bool = True,
    ) -> None:
        super().__init__(parent, style="Workspace.TFrame")
        self._summary_fn = summary_fn
        self._warning_fn = warning_fn
        self._relayout = relayout
        self._expand_text = expand_text
        self._collapse_text = collapse_text
        self._expanded = expanded
        self._traces: list[tuple[tk.Variable, str]] = []
        self.columnconfigure(0, weight=1)

        row_index = 0
        if divider:
            ttk.Separator(self, orient="horizontal").grid(
                row=row_index, column=0, columnspan=2, sticky="ew", pady=(px(self, SP_2), px(self, SP_2))
            )
            row_index += 1

        header = ttk.Frame(self, style="Workspace.TFrame")
        header.grid(row=row_index, column=0, columnspan=2, sticky="ew")
        header.columnconfigure(0, weight=1)

        self.summary_var = tk.StringVar(self)
        self.summary_label = ttk.Label(header, textvariable=self.summary_var, style="FormSubtle.TLabel",
                                       justify="left", cursor="hand2")
        self.summary_label.grid(row=0, column=0, sticky="w")
        wrap_to_width(self.summary_label, header, inset=px(self, 72))
        self.summary_label.bind("<Button-1>", lambda _e: self.toggle(), add="+")

        self.toggle_button = ttk.Button(
            header,
            text=collapse_text if expanded else expand_text,
            command=self.toggle,
            style="SummaryLink.TButton",
        )
        self.toggle_button.grid(row=0, column=1, sticky="e", padx=(px(self, SP_2), 0))

        self.content = ttk.Frame(self, style="Workspace.TFrame", padding=(0, px(self, SP_2), 0, 0))
        self.content.columnconfigure(0, weight=1)
        self._content_row = row_index + 1
        if expanded:
            self.content.grid(row=self._content_row, column=0, columnspan=2, sticky="ew")

        for variable in watch:
            token = variable.trace_add("write", lambda *_args: self.refresh())
            self._traces.append((variable, token))
        self.bind("<Destroy>", self._cleanup, add="+")
        self.refresh()

    def _cleanup(self, event) -> None:
        if event.widget is self:
            for variable, token in self._traces:
                try:
                    variable.trace_remove("write", token)
                except tk.TclError:
                    pass
            self._traces.clear()

    @property
    def expanded(self) -> bool:
        return self._expanded

    def refresh(self) -> None:
        self.summary_var.set(self._summary_fn())
        warn = bool(self._warning_fn()) if self._warning_fn is not None else False
        self.summary_label.configure(style="FormWarning.TLabel" if warn else "FormSubtle.TLabel")

    def toggle(self) -> None:
        self.set_expanded(not self._expanded)

    def ensure_expanded(self) -> None:
        if not self._expanded:
            self.set_expanded(True)

    def set_expanded(self, expanded: bool) -> None:
        if self._expanded == expanded:
            return
        self._expanded = expanded
        if expanded:
            self.content.grid(row=self._content_row, column=0, columnspan=2, sticky="ew")
            self.toggle_button.configure(text=self._collapse_text)
        else:
            self.content.grid_remove()
            self.toggle_button.configure(text=self._expand_text)
        if self._relayout is not None:
            self._relayout()
