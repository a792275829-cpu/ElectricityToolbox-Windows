"""Compact PathChip control: path-as-control with inline folder open & hover tooltip."""
from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import ttk

from toolbox_platform import open_path
from toolbox_ui_palette import BORDER, SURFACE, TEXT

from .tokens import SP_1, SP_2, px


class _HoverTooltip:
    """Lightweight delayed tooltip showing full paths without reserving layout space."""

    def __init__(self, widget: tk.Widget, text_fn: Callable[[], str]) -> None:
        self._widget = widget
        self._text_fn = text_fn
        self._after_id: str | None = None
        self._popup: tk.Toplevel | None = None

    def bind(self, target: tk.Widget) -> None:
        target.bind("<Enter>", self._schedule, add="+")
        target.bind("<Leave>", self._cancel, add="+")
        target.bind("<ButtonPress>", self._cancel, add="+")
        target.bind("<Destroy>", self._cancel, add="+")

    def _schedule(self, _event=None) -> None:
        self._cancel()
        self._after_id = self._widget.after(420, self._show)

    def _cancel(self, _event=None) -> None:
        if self._after_id is not None:
            try:
                self._widget.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None
        if self._popup is not None:
            try:
                self._popup.destroy()
            except tk.TclError:
                pass
            self._popup = None

    def _show(self) -> None:
        self._after_id = None
        text = self._text_fn().strip()
        if not text or not self._widget.winfo_exists():
            return
        popup = tk.Toplevel(self._widget)
        popup.wm_overrideredirect(True)
        popup.configure(background=BORDER, padx=1, pady=1)
        label = tk.Label(
            popup,
            text=text,
            background=SURFACE,
            foreground=TEXT,
            padx=8,
            pady=4,
            justify="left",
            wraplength=520,
        )
        label.pack()
        x = self._widget.winfo_rootx()
        y = self._widget.winfo_rooty() + self._widget.winfo_height() + 4
        popup.wm_geometry(f"+{x}+{y}")
        self._popup = popup


class PathChip(ttk.Frame):
    """Frameless compact path capsule: [status] [filename] [folder button]."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        variable: tk.StringVar,
        command: Callable[[], None],
        kind: str = "file",
        placeholder: str = "点击选择文件…",
        resolve: Callable[[str], Path] | None = None,
        allow_new: bool = False,
        extra_action: tuple[str, Callable[[], None]] | None = None,
    ) -> None:
        super().__init__(parent, style="PathChip.TFrame", padding=(px(parent, SP_2), px(parent, 5)),
                         takefocus=True, cursor="hand2")
        self.variable = variable
        self._pick = command
        self.kind = kind
        self._placeholder = placeholder or ("点击选择文件夹…" if kind == "dir" else "点击选择文件…")
        self._resolve = resolve
        self._allow_new = allow_new
        self._inline_folder = True
        self._folder_as_action = False
        self._disabled = False
        self._invalid = False
        self.columnconfigure(1, weight=1)

        self.status_label = ttk.Label(self, text="○", style="PathChip.Muted.TLabel", cursor="hand2")
        self.status_label.grid(row=0, column=0, padx=(0, px(self, 6)))
        self.name_var = tk.StringVar(self)
        self.name_label = ttk.Label(self, textvariable=self.name_var, style="PathChip.TLabel",
                                    anchor="w", cursor="hand2")
        self.name_label.grid(row=0, column=1, sticky="ew")

        self.folder_button = ttk.Button(
            self,
            text="目录",
            command=self.open_folder,
            style="PathChip.Action.TButton",
        )
        self.folder_button.grid(row=0, column=2, padx=(px(self, SP_1), 0))
        self.extra_action = None
        if extra_action is not None:
            title, callback = extra_action
            self.extra_action = ttk.Button(self, text=title, command=callback, style="PathChip.Action.TButton")
            self.extra_action.grid(row=0, column=3, padx=(px(self, 2), 0))

        self._menu = tk.Menu(self, tearoff=False)
        self._menu.add_command(label="更换路径…", command=self.invoke)
        self._menu.add_command(label="打开所在文件夹", command=self.open_folder)
        self._menu.add_command(label="复制完整路径", command=self.copy_path)

        tooltip = _HoverTooltip(self, lambda: self.variable.get())
        for widget in (self, self.status_label, self.name_label):
            widget.bind("<Button-1>", self._on_click, add="+")
            widget.bind("<Button-3>", self._on_context_menu, add="+")
            tooltip.bind(widget)
        self.bind("<Return>", self._on_click, add="+")
        self.bind("<space>", self._on_click, add="+")

        self._trace = variable.trace_add("write", lambda *_args: self.refresh())
        self.bind("<Destroy>", self._cleanup, add="+")
        self.refresh()

    def _cleanup(self, event) -> None:
        if event.widget is self and self._trace:
            try:
                self.variable.trace_remove("write", self._trace)
            except tk.TclError:
                pass
            self._trace = None

    def _resolved_path(self) -> Path | None:
        raw = self.variable.get().strip()
        if not raw:
            return None
        try:
            return self._resolve(raw) if self._resolve is not None else Path(raw).expanduser()
        except (OSError, RuntimeError, ValueError):
            return None

    def refresh(self) -> None:
        raw = self.variable.get().strip()
        if not raw:
            self.status_label.configure(text="○", style="PathChip.Muted.TLabel")
            self.name_var.set(self._placeholder)
            self.name_label.configure(style="PathChip.Muted.TLabel")
            self.folder_button.grid_remove()
            return
        path = self._resolved_path()
        display = path.name if path is not None and path.name else raw
        exists = False
        if path is not None:
            try:
                exists = path.is_dir() if self.kind == "dir" else path.is_file()
            except OSError:
                exists = False
        if exists:
            self.status_label.configure(text="✓", style="PathChip.Success.TLabel")
            self.name_label.configure(style="PathChip.TLabel")
        elif self._allow_new:
            self.status_label.configure(text="·", style="PathChip.Muted.TLabel")
            self.name_label.configure(style="PathChip.TLabel")
        else:
            self.status_label.configure(text="!", style="PathChip.Warning.TLabel")
            self.name_label.configure(style="PathChip.TLabel")
        self.name_var.set(display)
        if self._inline_folder and not self.folder_button.winfo_manager():
            self.folder_button.grid()
        self._apply_frame_style()

    def _apply_frame_style(self) -> None:
        self.configure(style="PathChip.Error.TFrame" if self._invalid else "PathChip.TFrame")

    def state(self, statespec=None):
        if statespec is not None:
            for item in statespec:
                if item == "disabled":
                    self._disabled = True
                elif item == "!disabled":
                    self._disabled = False
                elif item == "invalid":
                    self._invalid = True
                elif item == "!invalid":
                    self._invalid = False
            child_state = ["disabled" if self._disabled else "!disabled"]
            self.folder_button.state(child_state)
            if self.extra_action is not None:
                self.extra_action.state(child_state)
            self._apply_frame_style()
        return super().state(statespec)

    def instate(self, statespec, callback=None):
        if tuple(statespec) == ("disabled",):
            return self._disabled
        if tuple(statespec) == ("invalid",):
            return self._invalid
        return super().instate(statespec, callback)

    def _on_click(self, _event=None):
        self.invoke()
        return "break"

    def invoke(self) -> None:
        if not self._disabled:
            self._pick()

    def use_folder_as_action(self) -> None:
        """A fixed workbook opens its directory and cannot be replaced here."""
        self.use_footer_folder()
        self._folder_as_action = True
        self._menu.delete(0)

    @property
    def opens_folder(self) -> bool:
        return self._folder_as_action or bool(self.folder_button.winfo_manager())

    def use_footer_folder(self) -> None:
        self._inline_folder = False
        self.folder_button.grid_remove()

    def folder_path(self) -> Path | None:
        path = self._resolved_path()
        return path if path is None or self.kind == "dir" else path.parent

    def open_folder(self) -> None:
        if self._disabled:
            return
        target = self.folder_path()
        if target is None:
            return
        while not target.exists() and target != target.parent:
            target = target.parent
        if target.exists():
            try:
                open_path(target)
            except OSError:
                pass

    def copy_path(self) -> None:
        raw = self.variable.get().strip()
        if raw:
            self.clipboard_clear()
            self.clipboard_append(raw)

    def _on_context_menu(self, event) -> str:
        if self._disabled:
            return "break"
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()
        return "break"
