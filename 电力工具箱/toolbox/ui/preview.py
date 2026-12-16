from tkinter import ttk

from .file_list import compact_table
from .form import FormCard
from .tokens import SP_2, px, wrap_to_width


class PreviewCard(FormCard):
    def __init__(self, parent, *, text="", headings, relayout):
        super().__init__(parent, text=text)
        self.relayout = relayout
        ttk.Separator(self, orient="horizontal").grid(
            row=0, column=0, columnspan=3, sticky="ew", pady=(px(self, SP_2), px(self, SP_2))
        )
        self.summary = ttk.Label(self, style="FormSubtle.TLabel", justify="left")
        self.summary.grid(row=1, column=0, columnspan=2, sticky="ew")
        wrap_to_width(self.summary, self, inset=px(self, 110))
        self.toggle = ttk.Button(self, text="收起预览", command=self._toggle, style="GhostAction.TButton")
        self.toggle.grid(row=1, column=2, sticky="e")
        self.panel = ttk.Frame(self, style="FormSection.TFrame")
        self.panel.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(px(self, SP_2), 0))
        self.table = compact_table(self.panel, [
            (f"c{index}", title, 105, True, "w") for index, title in enumerate(headings)
        ], height=4)
        self.columns = self.table.cget("columns")
        self.first_heading = headings[0]

    def show(self, summary, rows, *, single_column=False):
        self._clear()
        self.summary.configure(text=summary, style="FormSubtle.TLabel")
        self.table.configure(displaycolumns=self.columns[:1] if single_column else "#all")
        self.table.heading(self.columns[0], text="摘要" if single_column else self.first_heading)
        for values in rows:
            self.table.insert("", "end", values=values)
        self.panel.grid()
        self.toggle.configure(text="收起预览")
        self.toggle.grid()
        self.grid()
        self.relayout()

    def invalidate(self):
        if not self.winfo_manager():
            return
        self._clear()
        self.summary.configure(text="参数已变更，请重新预览", style="FormWarning.TLabel")
        self.panel.grid_remove()
        self.toggle.grid_remove()
        self.relayout()

    def _clear(self):
        self.table.delete(*self.table.get_children())

    def _toggle(self):
        if self.panel.winfo_manager():
            self.panel.grid_remove()
            self.toggle.configure(text="展开预览")
        else:
            self.panel.grid()
            self.toggle.configure(text="收起预览")
        self.relayout()
