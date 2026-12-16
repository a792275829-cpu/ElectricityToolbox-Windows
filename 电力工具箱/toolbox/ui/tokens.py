"""Logical dimensions and typography for the Tk workspace."""
from toolbox_platform import window_scale
from toolbox_ui_palette import FORM_PADDING
from tkinter import font, ttk

SP_1, SP_2, SP_3, SP_4, SP_6 = 4, 8, 12, 16, 24
PAGE_PAD = SP_6
CARD_PAD = FORM_PADDING
FS_TITLE, FS_H2, FS_BODY, FS_CAPTION, FS_NUM = 18, 12, 10, 9, 17
CTRL_H = 32
TOOLBAR_H = 40
FORM_LABEL_W = 112
RAIL_WIDTH = 320
SIDEBAR_W = 204
SIDEBAR_COLLAPSE_W = 760
CANVAS_PAD_X = 28
FORM_MAX_W = 700
POPOVER_W = 324
POPOVER_H = 336
CHIP_H = 34
COMPACT_HEIGHT = 600
CARD_GAP = SP_3
TREE_ROW_H = 28
TASK_ROW_H = 30
RESULT_BAR_MAX_H = 44
DETAIL_CARD_PAD = SP_3


def px(widget, value: int) -> int:
    return round(value * window_scale(widget))


def wrap_to_width(label, container, *, inset=0) -> None:
    """Follow the allocated width without letting text size the container."""
    def fit(event):
        width = max(1, event.width - inset)
        if str(label.cget("wraplength")) != str(width):
            label.configure(wraplength=width)

    label.configure(wraplength=1)
    container.bind("<Configure>", fit, add="+")


def fit_text(label, text, width, *, lines=1):
    """Fit text to a themed label with a fixed number of lines."""
    text = " ".join(str(text).split())
    name = label.cget("font") or ttk.Style(label).lookup(label.cget("style"), "font") or "TkDefaultFont"
    measure = font.Font(root=label, font=name).measure
    fitted = []
    for index in range(lines):
        if measure(text) <= width:
            fitted.append(text)
            break
        suffix = "…" if index + 1 == lines else ""
        left, right = 0, len(text)
        while left < right:
            middle = (left + right + 1) // 2
            if measure(text[:middle] + suffix) <= width:
                left = middle
            else:
                right = middle - 1
        fitted.append(text[:left].rstrip() + suffix)
        text = text[left:].lstrip()
    return "\n".join(fitted)
