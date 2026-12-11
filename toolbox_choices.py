"""Shared choice controls retaining ttk variables, commands and keyboard input."""
from tkinter import ttk

from PIL import Image, ImageDraw, ImageTk

from toolbox_platform import window_scale, windows_high_contrast
from toolbox_ui_palette import ACCENT, CONTROL_BORDER, DISABLED_SURFACE, DISABLED_TEXT, ON_ACCENT, SURFACE


def configure_checkbuttons(style: ttk.Style) -> None:
    element = "Toolbox.Check"
    if element in style.element_names():
        return

    root = style.master.nametowidget(".")
    dpi = window_scale(root)
    size = round(22 * dpi)
    if windows_high_contrast():
        def system_color(name):
            return tuple(channel // 257 for channel in root.winfo_rgb(name))

        surface = system_color("SystemWindow")
        border = system_color("SystemWindowText")
        accent = system_color("SystemHighlight")
        mark = system_color("SystemHighlightText")
        disabled_edge = system_color("SystemGrayText")
        disabled_surface = surface
    else:
        surface, border, accent, mark = SURFACE, CONTROL_BORDER, ACCENT, ON_ACCENT
        disabled_edge, disabled_surface = DISABLED_TEXT, DISABLED_SURFACE

    def indicator(*, selected=False, disabled=False, emphasized=False):
        def pixel(value):
            return round(value * size * 3 / 22)

        bitmap = Image.new("RGBA", (size * 3, size * 3))
        draw = ImageDraw.Draw(bitmap)
        edge = disabled_edge if disabled else accent if selected or emphasized else border
        fill = disabled_surface if disabled else accent if selected else surface
        draw.rounded_rectangle(
            (pixel(1), pixel(1), pixel(21) - 1, pixel(21) - 1),
            radius=pixel(4), fill=fill, outline=edge, width=pixel(2 if emphasized else 1.5),
        )
        if selected:
            draw.line(
                [(pixel(6), pixel(11)), (pixel(9.5), pixel(14.5)), (pixel(16), pixel(7.5))],
                fill=disabled_edge if disabled else mark, width=pixel(2.5), joint="curve",
            )
        return ImageTk.PhotoImage(
            bitmap.resize((size, size), Image.Resampling.LANCZOS), master=root,
        )

    normal = indicator()
    selected = indicator(selected=True)
    disabled = indicator(disabled=True)
    disabled_selected = indicator(disabled=True, selected=True)
    emphasized = indicator(emphasized=True)
    style.element_create(
        element, "image", normal,
        ("disabled", "selected", disabled_selected), ("disabled", disabled),
        ("selected", selected), ("focus", emphasized), ("active", emphasized),
        sticky="w", width=size + round(6 * dpi),
    )
    # Tk keeps the image names, so retain the image objects for each theme.
    if not hasattr(root, "_toolbox_checkbutton_images"):
        root._toolbox_checkbutton_images = []
    root._toolbox_checkbutton_images.extend((normal, selected, disabled, disabled_selected, emphasized))
    style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nsew", "children": [
        (element, {"side": "left", "sticky": "w"}),
        ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
            ("Checkbutton.label", {"sticky": "nsew"}),
        ]}),
    ]})])


class OptionCheckbutton(ttk.Checkbutton):
    """Independent multi-select option with a selected surface and check mark."""
    def __init__(self, parent, **kwargs):
        kwargs.setdefault("style", "Option.TCheckbutton")
        super().__init__(parent, **kwargs)


class SettingCheckbutton(ttk.Checkbutton):
    """Single boolean setting using the application's standard check indicator."""
    def __init__(self, parent, **kwargs):
        configure_checkbuttons(ttk.Style(parent))
        super().__init__(parent, **kwargs)


class SegmentedGroup(ttk.Frame):
    """Mutually exclusive choices; expose native radios for busy-state handling."""
    def __init__(self, parent, *, variable, choices, command=None):
        super().__init__(parent, style="ChoiceGroup.TFrame", padding=2)
        self.buttons = []
        for index, (value, label) in enumerate(choices):
            button = ttk.Radiobutton(self, text=label, variable=variable, value=value,
                                     command=command, style="Segment.TRadiobutton")
            button.grid(row=0, column=index, sticky="nsew")
            self.columnconfigure(index, weight=1, uniform="choice")
            self.buttons.append(button)
