"""Bottom-left sidebar status pill and floating 3-tab utility popover."""
from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import ttk

from ..runtime import TaskRegistry, ToolPaths
from .credentials_panel import CredentialsPanel
from .diagnostic_center import DiagnosticCenterPanel
from .task_center import TaskCenter
from .tokens import POPOVER_H, POPOVER_W, SP_1, SP_2, SP_3, px
from .viewport import Viewport

TAB_TASKS = "任务"
TAB_ACCOUNT = "清能账号"
TAB_DIAGNOSTICS = "诊断"
POPOVER_TABS = (TAB_TASKS, TAB_ACCOUNT, TAB_DIAGNOSTICS)


class SidebarStatusPill(ttk.Frame):
    """Quiet bottom-left status pill that opens the 3-tab utility popover."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        version: str,
        command: Callable[[], None],
        source_mode: bool = False,
    ) -> None:
        super().__init__(parent, style="StatusPill.TFrame", padding=(px(parent, SP_2), px(parent, 6)),
                         takefocus=True, cursor="hand2")
        self._command = command
        self._source_mode = source_mode
        self._running = 0
        self._attention = 0
        self._account_kind = "neutral"
        self._account_relevant = False

        self.dot_label = ttk.Label(self, text="●", style="StatusPill.OkDot.TLabel", cursor="hand2")
        self.dot_label.pack(side="left", padx=(0, px(self, 5)))
        self.text_var = tk.StringVar(self, "开发模式" if source_mode else "正常运行")
        self.text_label = ttk.Label(self, textvariable=self.text_var, style="StatusPill.TLabel", cursor="hand2")
        self.text_label.pack(side="left")
        self.version_label = ttk.Label(self, text=version, style="StatusPill.Version.TLabel", cursor="hand2")
        self.version_label.pack(side="right", padx=(px(self, SP_2), 0))

        for widget in (self, self.dot_label, self.text_label, self.version_label):
            widget.bind("<Button-1>", self._on_click, add="+")
        self.bind("<Return>", self._on_click, add="+")
        self.bind("<space>", self._on_click, add="+")
        self._refresh()

    def _on_click(self, _event=None):
        self.invoke()
        return "break"

    def invoke(self) -> None:
        self._command()

    def set_task_state(self, running: int, attention: int, *, completed: bool = False) -> None:
        self._running = running
        self._attention = attention
        self._refresh()

    def set_account_state(self, kind: str, *, relevant: bool | None = None) -> None:
        self._account_kind = kind
        if relevant is not None:
            self._account_relevant = relevant
        self._refresh()

    def preferred_tab(self) -> str:
        if self._running or self._attention:
            return TAB_TASKS
        if self._account_relevant and self._account_kind in {"error", "manual"}:
            return TAB_ACCOUNT
        return TAB_TASKS

    def _refresh(self) -> None:
        if self._running:
            self.dot_label.configure(style="StatusPill.BusyDot.TLabel")
            self.text_var.set(f"运行中 {self._running}" if not self._attention
                              else f"运行中 {self._running} · 需关注 {self._attention}")
        elif self._attention:
            self.dot_label.configure(style="StatusPill.WarnDot.TLabel")
            self.text_var.set(f"需关注 {self._attention}")
        elif self._account_relevant and self._account_kind in {"error", "manual"}:
            self.dot_label.configure(style="StatusPill.WarnDot.TLabel")
            self.text_var.set("清能需登录")
        else:
            self.dot_label.configure(style="StatusPill.OkDot.TLabel")
            self.text_var.set("开发模式" if self._source_mode else "正常运行")


class UtilityPopover(ttk.Frame):
    """Floating 3-tab popover (任务 | 清能账号 | 诊断) anchored above the sidebar pill."""

    def __init__(
        self,
        root: tk.Misc,
        *,
        registry: TaskRegistry,
        paths: ToolPaths,
        open_page: Callable[[str], None] | None = None,
        retry_task: Callable[[str], None] | None = None,
        on_summary: Callable[..., None] | None = None,
        check_updates: Callable[[], None] | None = None,
        restart: Callable[[], None] | None = None,
        on_visibility_change: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(root, style="Popover.TFrame", padding=px(root, SP_2))
        self._owner_root = root
        self._visible = False
        self._anchor: tk.Widget | None = None
        self._on_visibility_change = on_visibility_change
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        self.tab_var = tk.StringVar(self, TAB_TASKS)
        track = ttk.Frame(self, style="PopoverTrack.TFrame", padding=px(self, 3))
        track.grid(row=0, column=0, sticky="ew", pady=(0, px(self, SP_2)))
        self.tabs: dict[str, ttk.Radiobutton] = {}
        for index, name in enumerate(POPOVER_TABS):
            track.columnconfigure(index, weight=1, uniform="poptab")
            button = ttk.Radiobutton(
                track,
                text=name,
                value=name,
                variable=self.tab_var,
                style="PopoverTab.TRadiobutton",
                command=lambda tab=name: self.select_tab(tab),
            )
            button.grid(row=0, column=index, sticky="nsew")
            self.tabs[name] = button

        self.body = ttk.Frame(self, style="Panel.TFrame")
        self.body.grid(row=1, column=0, sticky="nsew")
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(0, weight=1)

        self.task_counts = tk.StringVar(self, "运行中 0 · 需关注 0")
        self.task_center = TaskCenter(
            self.body,
            registry,
            open_page=open_page,
            retry_task=retry_task,
            counts=self.task_counts,
            show_title=False,
            compact_empty=True,
            on_summary=on_summary,
        )
        self.credentials_panel = CredentialsPanel(self.body, paths.workspace, show_title=False)

        self._diagnostics_holder = ttk.Frame(self.body, style="Panel.TFrame")
        self._diagnostics_holder.columnconfigure(0, weight=1)
        self._diagnostics_holder.rowconfigure(0, weight=1)
        self._diagnostics_viewport = Viewport(
            self._diagnostics_holder,
            width=px(self, POPOVER_W - SP_2 * 2),
            style="Panel.TFrame",
        )
        self._diagnostics_viewport.grid(row=0, column=0, sticky="nsew")
        self._diagnostics_viewport.content.columnconfigure(0, weight=1)
        self.diagnostic_center = DiagnosticCenterPanel(self._diagnostics_viewport.content, paths, show_title=False)
        self.diagnostic_center.grid(row=0, column=0, sticky="nsew")

        self.update_button: ttk.Button | None = None
        self.restart_button: ttk.Button | None = None
        if check_updates is not None or restart is not None:
            footer = ttk.Frame(self._diagnostics_holder, style="Panel.TFrame", padding=(px(self, SP_2), px(self, SP_1)))
            footer.grid(row=1, column=0, sticky="ew")
            ttk.Separator(footer, orient="horizontal").pack(fill="x", pady=(0, px(self, SP_1)))
            row = ttk.Frame(footer, style="Panel.TFrame")
            row.pack(fill="x")
            if check_updates is not None:
                self.update_button = ttk.Button(row, text="检查更新", command=check_updates, style="GhostAction.TButton")
                self.update_button.pack(side="left")
            if restart is not None:
                self.restart_button = ttk.Button(row, text="重启应用", command=restart, style="GhostAction.TButton")
                self.restart_button.pack(side="right")

        self._panels: dict[str, tk.Widget] = {
            TAB_TASKS: self.task_center,
            TAB_ACCOUNT: self.credentials_panel,
            TAB_DIAGNOSTICS: self._diagnostics_holder,
        }
        self._active_tab = TAB_TASKS
        self.task_center.grid(row=0, column=0, sticky="nsew")

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def current_tab(self) -> str:
        return self._active_tab

    def bind_anchor(self, anchor: tk.Widget) -> None:
        self._anchor = anchor

    def select_tab(self, tab: str) -> None:
        alias = {"任务中心": TAB_TASKS, "账号": TAB_ACCOUNT, "诊断": TAB_DIAGNOSTICS}
        normalized = alias.get(tab, tab)
        if normalized not in self._panels:
            normalized = TAB_TASKS
        self._active_tab = normalized
        if self.tab_var.get() != normalized:
            self.tab_var.set(normalized)
        for name, panel in self._panels.items():
            if name == normalized:
                panel.grid(row=0, column=0, sticky="nsew")
            else:
                panel.grid_remove()
        if self._visible:
            self.reposition()

    def open(self, tab: str | None = None) -> None:
        if tab is not None:
            self.select_tab(tab)
        self._visible = True
        self.reposition()
        self.lift()
        if self._on_visibility_change is not None:
            self._on_visibility_change(True)

    def close(self) -> None:
        if not self._visible:
            return
        self._visible = False
        self.place_forget()
        if self._on_visibility_change is not None:
            self._on_visibility_change(False)

    def toggle(self, tab: str | None = None) -> None:
        if self._visible and (tab is None or tab == self._active_tab):
            self.close()
        else:
            self.open(tab or self._active_tab)

    def reposition(self) -> None:
        if not self._visible:
            return
        root_w = max(1, self._owner_root.winfo_width())
        root_h = max(1, self._owner_root.winfo_height())
        margin = px(self._owner_root, SP_2)
        width = min(px(self._owner_root, POPOVER_W), max(px(self._owner_root, 240), root_w - margin * 2))
        height = min(px(self._owner_root, POPOVER_H), max(px(self._owner_root, 200), root_h - px(self._owner_root, 72)))
        if self._active_tab == TAB_TASKS and not self.task_center.has_records():
            height = min(height, px(self._owner_root, 148))
        x = margin
        y = max(margin, root_h - height - px(self._owner_root, 52))
        if self._anchor is not None and self._anchor.winfo_ismapped():
            anchor_y = self._anchor.winfo_rooty() - self._owner_root.winfo_rooty()
            anchor_x = self._anchor.winfo_rootx() - self._owner_root.winfo_rootx()
            x = max(margin, min(anchor_x, root_w - width - margin))
            y = max(margin, anchor_y - height - px(self._owner_root, SP_1))
        self.place(x=x, y=y, width=width, height=height)
        self.lift()

    def contains_widget(self, widget: tk.Misc | None) -> bool:
        current = widget
        while current is not None:
            if current is self or current is self._anchor:
                return True
            current = getattr(current, "master", None)
        return False
