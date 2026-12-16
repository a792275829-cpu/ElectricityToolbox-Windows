from pathlib import Path
from tkinter import ttk

from toolbox_platform import open_path

from .form import FormCard
from .tokens import SP_1, SP_2, px


def compact_table(parent, columns, *, height, selectmode="browse", style="Compact.Treeview"):
    """Grid a vertically scrolling table with shrinkable text columns."""
    parent.columnconfigure(0, weight=1)
    parent.rowconfigure(0, weight=1)
    table = ttk.Treeview(parent, columns=[column[0] for column in columns], show="headings",
                         height=height, selectmode=selectmode, style=style)
    table.grid(row=0, column=0, sticky="nsew")
    for key, title, width, stretch, anchor in columns:
        table.heading(key, text=title, anchor=anchor)
        table.column(key, width=px(parent, width), minwidth=px(parent, 24 if stretch else width),
                     stretch=stretch, anchor=anchor)
    scrollbar = ttk.Scrollbar(parent, orient="vertical", command=table.yview)
    parent.columnconfigure(1, minsize=scrollbar.winfo_reqwidth())

    def scroll(first, last):
        scrollbar.set(first, last)
        needed = float(first) > 0 or float(last) < 1
        shown = bool(scrollbar.winfo_manager())
        if needed and not shown:
            scrollbar.grid(row=0, column=1, sticky="ns")
        elif shown and not needed:
            scrollbar.grid_remove()

    table.configure(yscrollcommand=scroll)
    return table


def file_size(value):
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.0f} KB"
    return f"{value} B"


class FileListCard(FormCard):
    def __init__(self, parent, *, text="", add, changed, auxiliary=None, summary=None,
                 empty_prompt="点击添加文件"):
        super().__init__(parent, text=text)
        self.paths = []
        self.changed = changed
        self.summarize = summary
        self.busy = False
        self._add = add
        self._auxiliary_spec = auxiliary

        self.empty_zone = ttk.Frame(self, style="EmptyDrop.TFrame",
                                    padding=(px(self, SP_2), px(self, 22)), cursor="hand2")
        self.empty_zone.columnconfigure(0, weight=1)
        self.empty = ttk.Label(self.empty_zone, text=f"+ {empty_prompt}", style="EmptyDrop.TLabel",
                               justify="center", cursor="hand2")
        self.empty.grid(row=0, column=0)
        for widget in (self.empty_zone, self.empty):
            widget.bind("<Button-1>", self._on_empty_click, add="+")
        self._empty_aux = None
        if auxiliary:
            title, command = auxiliary
            self._empty_aux = ttk.Button(self.empty_zone, text=title, command=command, style="SummaryLink.TButton")
            self._empty_aux.grid(row=1, column=0, pady=(px(self, SP_1), 0))

        self._bar = bar = ttk.Frame(self, style="FormSection.TFrame")
        self.add_button = ttk.Button(bar, text="+ 添加", command=add, style="GhostAction.TButton")
        self.add_button.pack(side="left")
        self.auxiliary = None
        if auxiliary:
            title, command = auxiliary
            self.auxiliary = ttk.Button(bar, text=title, command=command, style="GhostAction.TButton")
            self.auxiliary.pack(side="left", padx=(px(self, SP_1), 0))
        self.clear_button = ttk.Button(bar, text="清空", command=self.clear, style="GhostAction.TButton")
        self.clear_button.pack(side="right")
        self.remove_button = ttk.Button(bar, text="移除选中", command=self.remove_selected, style="Danger.TButton")
        self.summary = ttk.Label(bar, style="FormSubtle.TLabel")
        self.summary.pack(side="right", padx=(0, px(self, SP_2)))

        self._panel = panel = ttk.Frame(self, style="FormSection.TFrame")
        self.table = compact_table(panel, (
            ("name", "文件名", 180, True, "w"),
            ("meta", "状态 / 大小", 96, False, "e"),
        ), height=4, selectmode="extended")
        self.table.bind("<<TreeviewSelect>>", self._sync_buttons)
        for key in ("<Delete>", "<BackSpace>"):
            self.table.bind(key, self.remove_selected)
        self.table.bind("<Control-a>", self._select_all)
        self.table.bind("<Double-Button-1>", self._open_folder)
        self.set_paths(())

    def _on_empty_click(self, _event=None):
        if not self.busy:
            self._add()
        return "break"

    def set_paths(self, paths):
        previous = {self.paths[int(key)] for key in self.table.selection()}
        self.paths = list(paths)
        self.table.delete(*self.table.get_children())
        total = 0
        for index, path in enumerate(self.paths):
            try:
                size = path.stat().st_size
            except OSError:
                meta = "⚠ 文件缺失"
            else:
                total += size
                meta = file_size(size)
            self.table.insert("", "end", iid=str(index), values=(path.name, meta))
            if path in previous:
                self.table.selection_add(str(index))
        warning = self.summarize(self.paths) if self.summarize else ""
        text = f"已选 {len(self.paths)} 个 · {file_size(total)}"
        self.summary.configure(text=f"{text} · {warning}" if warning else text,
                               style="FormWarning.TLabel" if warning else "FormSubtle.TLabel")
        if self.paths:
            self.empty_zone.grid_remove()
            self._bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, px(self, SP_1)))
            self._panel.grid(row=1, column=0, columnspan=2, sticky="nsew")
        else:
            self._bar.grid_remove()
            self._panel.grid_remove()
            self.empty_zone.grid(row=0, column=0, columnspan=2, sticky="ew")
        self._sync_buttons()

    def set_busy(self, busy):
        self.busy = busy
        self.table.state(["disabled" if busy else "!disabled"])
        self._sync_buttons()

    def _sync_buttons(self, _event=None):
        selected_count = len(self.table.selection())
        for button, enabled in (
            (self.add_button, True),
            (self.auxiliary, True),
            (self._empty_aux, True),
            (self.remove_button, selected_count > 0),
            (self.clear_button, bool(self.paths)),
        ):
            if button is not None:
                button.state(["!disabled" if enabled and not self.busy else "disabled"])
        if selected_count > 0 and self.paths:
            self.remove_button.configure(text=f"移除选中 ({selected_count})")
            if not self.remove_button.winfo_manager():
                self.remove_button.pack(side="right", padx=(0, px(self, SP_1)))
        elif self.remove_button.winfo_manager():
            self.remove_button.pack_forget()

    def remove_selected(self, _event=None):
        if not self.busy:
            selected = set(self.table.selection())
            if selected:
                self.changed([path for index, path in enumerate(self.paths) if str(index) not in selected])
        return "break"

    def clear(self):
        from ..page_support import confirm_clear_files

        if not self.busy and confirm_clear_files(self, len(self.paths)):
            self.changed([])

    def _select_all(self, _event):
        if not self.busy:
            self.table.selection_set(self.table.get_children())
        return "break"

    def _open_folder(self, event):
        row = self.table.identify_row(event.y)
        if row and not self.busy:
            try:
                open_path(Path(self.paths[int(row)]).parent)
            except OSError:
                self.summary.configure(text=str(self.paths[int(row)]), style="FormWarning.TLabel")
        return "break"
