"""Compact file picker shared by toolbox pages and standalone dialogs."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from toolbox_platform import window_scale, windows_high_contrast
from toolbox_ui_palette import DISABLED_TEXT, TEXT

class FileSelectButton(ttk.Button):
    def __init__(self, parent, *, text="选择文件", command=None):
        # Retain the descriptive text for keyboard/accessibility clients and
        # tests; only a clear plus sign is drawn on the button. No hover/focus
        # tooltip: it popped up under the button right after picking a file.
        style = ttk.Style(parent)
        style.configure("FileSelect.TButton", padding=5, width=0, anchor="center")
        self._icons = []
        inks = ("SystemButtonText", "SystemGrayText") if windows_high_contrast() else (TEXT, DISABLED_TEXT)
        scale = window_scale(parent)
        size, start, near, far, end = (round(value * scale) for value in (20, 4, 9, 11, 16))
        for ink in inks:
            icon = tk.PhotoImage(master=parent, width=size, height=size)
            icon.put(ink, to=(start, near, end, far))
            icon.put(ink, to=(near, start, far, end))
            self._icons.append(icon)
        super().__init__(parent, text=text, command=command, style="FileSelect.TButton",
                         image=(self._icons[0], "disabled", self._icons[1]), compound="image")
