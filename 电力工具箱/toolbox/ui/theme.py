from __future__ import annotations

from tkinter import font, ttk

from PIL import Image, ImageDraw, ImageTk
from toolbox_choices import configure_checkbuttons
from toolbox_platform import windows_high_contrast
from toolbox_ui_palette import (
    ACCENT, ACCENT_HOVER, ACCENT_TEXT, BACKGROUND, BORDER, CONTROL_BORDER,
    DISABLED_SURFACE, DISABLED_TEXT, ERROR, FIELD, HOVER, INPUT_BORDER, MUTED, ON_ACCENT,
    PRESSED, SELECTED, SIDEBAR, SUBTLE_TEXT, SUCCESS, SURFACE, TERRACOTTA, TEXT, WARNING,
    ERROR_BG, INFO, INFO_BG, SUCCESS_BG, WARNING_BG,
)

from .tokens import FS_BODY, FS_CAPTION, FS_H2, FS_NUM, FS_TITLE, SP_1, SP_2, SP_3, TASK_ROW_H, TREE_ROW_H, px


def _workspace_styles(style: ttk.Style, *, high_contrast: bool) -> None:
    style.configure("Rail.Segment.TRadiobutton", padding=(px(style.master, SP_2), px(style.master, SP_1)))
    family = font.nametofont("TkDefaultFont", root=style.master).actual("family")
    style.configure("ToolbarTitle.TLabel", font=(family, FS_H2, "bold"),
                    background="SystemWindow" if high_contrast else BACKGROUND,
                    foreground="SystemWindowText" if high_contrast else TEXT)
    style.configure("SidebarBrand.TLabel", font=(family, FS_H2, "bold"),
                    background="SystemWindow" if high_contrast else SIDEBAR,
                    foreground="SystemWindowText" if high_contrast else TEXT)
    style.configure("SidebarFooter.TLabel", font=(family, FS_CAPTION, "normal"),
                    background="SystemWindow" if high_contrast else SIDEBAR,
                    foreground="SystemWindowText" if high_contrast else MUTED)
    style.configure("Breadcrumb.TLabel", font=(family, FS_CAPTION, "normal"),
                    background="SystemWindow" if high_contrast else BACKGROUND,
                    foreground="SystemWindowText" if high_contrast else MUTED)
    menu_bg = "SystemButtonFace" if high_contrast else BACKGROUND
    menu_fg = "SystemButtonText" if high_contrast else MUTED
    style.configure("Quiet.TMenubutton", padding=(px(style.master, SP_2), px(style.master, SP_1)),
                    background=menu_bg, foreground=menu_fg, arrowcolor=menu_fg,
                    borderwidth=0, relief="flat", bordercolor=menu_bg, lightcolor=menu_bg, darkcolor=menu_bg)
    if not high_contrast:
        style.map("Quiet.TMenubutton",
                  background=[("pressed", PRESSED), ("active", HOVER), ("!disabled", BACKGROUND)],
                  foreground=[("disabled", DISABLED_TEXT), ("active", TEXT), ("!disabled", MUTED)])
    for name, color in (("Verified", SUCCESS), ("Unverified", ERROR)):
        fg = "SystemButtonText" if high_contrast else color
        style.configure(f"{name}.Quiet.TMenubutton", padding=(px(style.master, SP_2), px(style.master, SP_1)),
                        background=menu_bg, foreground=fg, arrowcolor=menu_fg,
                        borderwidth=0, relief="flat", bordercolor=menu_bg, lightcolor=menu_bg, darkcolor=menu_bg)
        if not high_contrast:
            style.map(f"{name}.Quiet.TMenubutton",
                      background=[("pressed", PRESSED), ("active", HOVER), ("!disabled", BACKGROUND)],
                      foreground=[("disabled", DISABLED_TEXT), ("!disabled", color)])
    for name, foreground, background in (
        ("Success", SUCCESS, SUCCESS_BG), ("Warning", WARNING, WARNING_BG),
        ("Error", ERROR, ERROR_BG), ("Info", INFO, INFO_BG),
    ):
        if high_contrast:
            foreground, background = "SystemWindowText", "SystemWindow"
        style.configure(f"{name}.Result.TLabel", foreground=foreground, background=background,
                        padding=(px(style.master, SP_2), px(style.master, SP_1)))
        style.configure(f"{name}.Result.TFrame", background=background)
        if name in {"Warning", "Info"}:
            style.configure(f"RiskBanner.{name}.TLabel", foreground=foreground, background=background,
                            font=(family, FS_BODY, "bold"),
                            padding=(px(style.master, SP_3), px(style.master, SP_2)))
    for name, color in (("Attention", WARNING), ("PulseAttention", WARNING), ("Verified", SUCCESS), ("Unverified", ERROR)):
        style.configure(f"{name}.Quiet.TButton", foreground="SystemButtonText" if high_contrast else color)
        if not high_contrast:
            style.map(f"{name}.Quiet.TButton", foreground=[("disabled", DISABLED_TEXT), ("!disabled", color)])
    form_background = "SystemWindow" if high_contrast else BACKGROUND
    form_text = "SystemWindowText" if high_contrast else TEXT
    form_muted = "SystemWindowText" if high_contrast else MUTED
    form_subtle = "SystemWindowText" if high_contrast else SUBTLE_TEXT
    form_error = "SystemWindowText" if high_contrast else ERROR
    style.configure("FormLabel.TLabel", foreground=form_muted, background=form_background)
    for name in ("FormHint.TLabel", "FormSubtle.TLabel"):
        style.configure(name, foreground=form_subtle, background=form_background,
                        font=(family, FS_CAPTION))
    style.configure("FormWarning.TLabel", foreground=form_text if high_contrast else WARNING,
                    background=form_background)
    style.configure("PageSubtitle.TLabel", foreground=form_subtle, background=form_background,
                    font=(family, FS_CAPTION))
    style.configure("Divider.TFrame", background="SystemWindowText" if high_contrast else BORDER)
    style.configure("FormSection.TFrame", background=form_background)
    style.configure("FormSection.TLabel", background=form_background, foreground=form_text,
                    font=(family, FS_BODY, "bold"))
    chip_bg = "SystemWindow" if high_contrast else FIELD
    chip_border = "SystemWindowText" if high_contrast else CONTROL_BORDER
    style.configure("PathChip.TFrame", background=chip_bg, borderwidth=px(style.master, 1),
                    relief="solid", bordercolor=chip_border, lightcolor=chip_border, darkcolor=chip_border)
    style.configure("PathChip.Hover.TFrame", background="SystemWindow" if high_contrast else HOVER,
                    borderwidth=px(style.master, 1), relief="solid",
                    bordercolor="SystemHighlight" if high_contrast else ACCENT)
    style.configure("PathChip.Error.TFrame", background="SystemWindow" if high_contrast else ERROR_BG,
                    borderwidth=px(style.master, 1), relief="solid",
                    bordercolor="SystemWindowText" if high_contrast else ERROR)
    style.configure("PathChip.TLabel", background=chip_bg, foreground=form_text, font=(family, FS_BODY))
    style.configure("PathChip.Muted.TLabel", background=chip_bg, foreground=form_subtle, font=(family, FS_BODY))
    style.configure("PathChip.Success.TLabel", background=chip_bg,
                    foreground="SystemWindowText" if high_contrast else SUCCESS, font=(family, FS_BODY, "bold"))
    style.configure("PathChip.Warning.TLabel", background=chip_bg,
                    foreground="SystemWindowText" if high_contrast else WARNING, font=(family, FS_BODY, "bold"))
    style.configure("PathChip.Error.TLabel", background="SystemWindow" if high_contrast else ERROR_BG,
                    foreground="SystemWindowText" if high_contrast else ERROR, font=(family, FS_BODY, "bold"))
    style.configure("EmptyDrop.TFrame", background="SystemWindow" if high_contrast else DISABLED_SURFACE,
                    borderwidth=px(style.master, 1), relief="solid",
                    bordercolor="SystemWindowText" if high_contrast else CONTROL_BORDER)
    style.configure("EmptyDrop.TLabel", background="SystemWindow" if high_contrast else DISABLED_SURFACE,
                    foreground=form_muted, font=(family, FS_BODY))
    style.configure("EmptyDrop.Muted.TLabel", background="SystemWindow" if high_contrast else DISABLED_SURFACE,
                    foreground=form_subtle, font=(family, FS_CAPTION))
    pill_bg = "SystemWindow" if high_contrast else SURFACE
    style.configure("StatusPill.TFrame", background=pill_bg, borderwidth=px(style.master, 1), relief="solid",
                    bordercolor="SystemWindowText" if high_contrast else CONTROL_BORDER)
    style.configure("StatusPill.TLabel", background=pill_bg, foreground=form_text, font=(family, FS_CAPTION))
    style.configure("StatusPill.Version.TLabel", background=pill_bg, foreground=form_subtle, font=(family, FS_CAPTION))
    style.configure("StatusPill.OkDot.TLabel", background=pill_bg,
                    foreground="SystemWindowText" if high_contrast else SUCCESS, font=(family, FS_CAPTION))
    style.configure("StatusPill.BusyDot.TLabel", background=pill_bg,
                    foreground="SystemWindowText" if high_contrast else ACCENT, font=(family, FS_CAPTION))
    style.configure("StatusPill.WarnDot.TLabel", background=pill_bg,
                    foreground="SystemWindowText" if high_contrast else WARNING, font=(family, FS_CAPTION))
    style.configure("StatusPill.ErrDot.TLabel", background=pill_bg,
                    foreground="SystemWindowText" if high_contrast else ERROR, font=(family, FS_CAPTION))
    style.configure("Popover.TFrame", background=pill_bg, borderwidth=px(style.master, 1), relief="solid",
                    bordercolor="SystemWindowText" if high_contrast else CONTROL_BORDER)
    style.configure("PopoverTrack.TFrame", background="SystemWindow" if high_contrast else FIELD)
    style.configure("PopoverEmpty.TLabel", background=pill_bg, foreground=form_subtle, font=(family, FS_BODY))
    detail_background = "SystemWindow" if high_contrast else FIELD
    style.configure("DetailCard.TFrame", background=detail_background,
                    borderwidth=px(style.master, 1), relief="solid",
                    bordercolor="SystemWindowText" if high_contrast else BORDER)
    style.configure("DetailCard.TLabel", background=detail_background, foreground=form_text)
    for name, height in (("Compact", TREE_ROW_H), ("TaskCenter", TASK_ROW_H)):
        tree = f"{name}.Treeview"
        style.configure(tree, background=SURFACE if not high_contrast else "SystemWindow",
                        fieldbackground=SURFACE if not high_contrast else "SystemWindow",
                        foreground=form_text, borderwidth=0, rowheight=px(style.master, height))
        style.configure(f"{tree}.Heading", background=form_background if high_contrast else SIDEBAR,
                        foreground=form_muted, padding=px(style.master, SP_1))
        style.map(tree, background=[("selected", "SystemHighlight" if high_contrast else SELECTED)],
                  foreground=[("selected", "SystemHighlightText" if high_contrast else TEXT)])
    style.configure("Dismiss.Quiet.TButton", padding=(px(style.master, 6), px(style.master, 2)),
                    background="SystemButtonFace" if high_contrast else BACKGROUND,
                    foreground="SystemButtonText" if high_contrast else MUTED)
    for name in ("FormError.TLabel", "FormRequired.TLabel"):
        style.configure(name, foreground=form_error, background=form_background)
    if high_contrast:
        style.configure("Danger.TButton", foreground="SystemButtonText", background="SystemButtonFace")
        for btn in ("GhostAction.TButton", "SummaryLink.TButton", "SidebarToggle.TButton",
                    "PathChip.Action.TButton", "AuthHint.TButton", "PopoverTab.TRadiobutton"):
            style.configure(btn, foreground="SystemButtonText", background="SystemButtonFace")
    else:
        style.map("PulseAttention.Quiet.TButton", background=[("focus", SELECTED),
                  ("active", HOVER), ("!disabled", WARNING_BG)])
        _flat_button_style(style, "Danger.TButton", ERROR_BG, ERROR, hover=PRESSED, pressed=SELECTED,
                           padding=(px(style.master, SP_3), px(style.master, SP_2)), anchor="center")
        _flat_button_style(style, "GhostAction.TButton", BACKGROUND, MUTED, hover=HOVER, pressed=PRESSED,
                           padding=(px(style.master, SP_2), px(style.master, SP_2)), anchor="center")
        _flat_button_style(style, "SummaryLink.TButton", BACKGROUND, ACCENT, hover=SELECTED, pressed=PRESSED,
                           padding=(px(style.master, SP_2), px(style.master, SP_1)), anchor="center")
        _flat_button_style(style, "SidebarToggle.TButton", BACKGROUND, SUBTLE_TEXT, hover=HOVER, pressed=PRESSED,
                           padding=(px(style.master, 5), px(style.master, 2)), anchor="center")
        _flat_button_style(style, "PathChip.Action.TButton", FIELD, MUTED, hover=HOVER, pressed=PRESSED,
                           padding=(px(style.master, 6), px(style.master, 3)), anchor="center")
        _flat_button_style(style, "AuthHint.TButton", WARNING_BG, WARNING, hover=PRESSED, pressed=SELECTED,
                           padding=(px(style.master, SP_2), px(style.master, SP_1)), anchor="center")
        pop_tab = _rounded_element(style, "PopoverTab", FIELD, radius=5, backdrop=FIELD, states=(
            ("selected", SURFACE, BORDER),
            ("active", HOVER, None),
        ))
        style.layout("PopoverTab.TRadiobutton", [(pop_tab, {"sticky": "nsew", "children": [
            ("Radiobutton.padding", {"sticky": "nsew", "children": [
                ("Radiobutton.label", {"sticky": "nsew"}),
            ]}),
        ]})])
        style.configure("PopoverTab.TRadiobutton", padding=(px(style.master, SP_2), px(style.master, 5)),
                        anchor="center", foreground=MUTED, font=(family, FS_CAPTION))
        style.map("PopoverTab.TRadiobutton", foreground=[("selected", TEXT), ("active", TEXT)])


def _button_contents(name: str) -> tuple[str, dict]:
    label = ("Button.label", {"sticky": "nsew"})
    # Sidebar styles already show focus through their fill or outline.
    contents = label if name.startswith("Nav") else ("Button.focus", {
        "sticky": "nsew", "children": [label],
    })
    return "Button.padding", {"sticky": "nsew", "children": [contents]}


def _flat_button_style(style: ttk.Style, name: str, background: str, foreground: str,
                       *, hover: str, pressed: str, padding: tuple[int, int],
                       anchor: str) -> None:
    style.layout(name, [_button_contents(name)])
    style.configure(name, background=background, foreground=foreground, padding=padding, anchor=anchor,
                    width=-1, borderwidth=0, relief="flat", bordercolor=background,
                    lightcolor=background, darkcolor=background)
    style.map(name,
              background=[("disabled", background), ("pressed", pressed), ("focus", SELECTED), ("active", hover),
                          ("!disabled", background)],
              foreground=[("disabled", DISABLED_TEXT), ("focus", ACCENT_HOVER), ("!disabled", foreground)],
              relief=[("pressed", "flat"), ("active", "flat")])


def _rounded_element(style: ttk.Style, name: str, fill: str, *, outline: str | None = None,
                     states: tuple[tuple[str, str, str | None], ...] = (), radius: int = 5,
                     horizontal_rules: bool = False, backdrop: str | None = None,
                     left_accent: str | None = None) -> str:
    """Nine-slice surfaces retain native ttk focus and input behavior."""
    images = getattr(style.master, "_toolbox_theme_images", None)
    if images is None:
        images = style.master._toolbox_theme_images = []
    element = f"Toolbox{len(images)}.{name}"
    bitmaps = []

    def surface(color: str, edge: str | None):
        # ttk tiles the image center rather than stretching it. A 28 px image
        # leaves only a 4 px center on cards, producing thousands of repeated
        # image draws per panel. Keep a large tile and declare the small
        # minimum size separately so controls retain their compact geometry.
        size, scale = (512 if name == "Card" else 128), 3
        # All surfaces have a known solid parent color. Precompose the corners
        # instead of alpha-blending every tiled image on each hover.
        bg = backdrop if backdrop is not None else (SIDEBAR if name.startswith("Nav") or name == "Segment" else BACKGROUND)
        if horizontal_rules:
            bitmap = Image.new("RGB", (size, size), color)
            if edge is not None:
                draw = ImageDraw.Draw(bitmap)
                draw.line((0, 0, size - 1, 0), fill=edge)
                draw.line((0, size - 1, size - 1, size - 1), fill=edge)
        else:
            bitmap = Image.new("RGB", (size * scale, size * scale), bg)
            draw = ImageDraw.Draw(bitmap)
            draw.rounded_rectangle(
                (1, 1, size * scale - 2, size * scale - 2), radius=radius * scale,
                fill=color, outline=edge, width=scale if edge else 1,
            )
            if left_accent:
                bar_w = max(2, 3 * scale)
                inset = max(2, 4 * scale)
                draw.rounded_rectangle(
                    (1, inset, 1 + bar_w, size * scale - 1 - inset),
                    radius=scale, fill=left_accent,
                )
            bitmap = bitmap.resize((size, size), Image.Resampling.LANCZOS)
        if getattr(style.master, "_toolbox_collect_surface_specs", False):
            bitmaps.append(bitmap)
        result = ImageTk.PhotoImage(bitmap, master=style.master)
        images.append(result)
        return result

    default = surface(fill, outline)
    variants = [(state, surface(color, edge)) for state, color, edge in states]
    minimum = 2 * (radius + 2)
    style.element_create(element, "image", default, *variants, border=radius + 2,
                         width=minimum, height=minimum, padding=0, sticky="nsew")
    if bitmaps:
        from .surface_cache import SurfaceSpec
        specs = getattr(style.master, "_toolbox_surface_specs", None)
        if specs is None:
            specs = style.master._toolbox_surface_specs = {}
        specs[element] = SurfaceSpec(tuple(bitmaps), tuple(state for state, _color, _edge in states), radius + 2, minimum)
    return element


def _button_style(style: ttk.Style, name: str, fill: str, foreground: str,
                  *, outline: str | None = None, hover: str, pressed: str,
                  padding: tuple[int, int] = (12, 7), anchor: str = "center",
                  left_accent: str | None = None) -> None:
    background = SIDEBAR if name.startswith("Nav") else BACKGROUND
    if outline is None and fill == background and left_accent is None:
        # Resting surface equals the parent colour: skip the rounded image blit
        # and keep the highlight states as flat fills.
        _flat_button_style(style, name, background, foreground, hover=hover,
                           pressed=pressed, padding=padding, anchor=anchor)
        return
    element = _rounded_element(style, name, fill, outline=outline, left_accent=left_accent, states=(
        ("disabled", DISABLED_SURFACE, BORDER if outline else None),
        ("pressed", pressed, outline),
        ("focus", hover, foreground if fill == ACCENT else ACCENT),
        ("active", hover, outline),
    ))
    style.layout(name, [(element, {"sticky": "nsew", "children": [_button_contents(name)]})])
    style.configure(name, background=background, foreground=foreground, padding=padding, anchor=anchor,
                    width=-1, borderwidth=0, relief="flat", bordercolor=background,
                    lightcolor=background, darkcolor=background)
    style.map(name, foreground=[("disabled", DISABLED_TEXT), ("!disabled", foreground)])


def _choice_styles(style: ttk.Style) -> None:
    configure_checkbuttons(style)
    style.configure("TCheckbutton", padding=(0, 6), background=BACKGROUND, foreground=TEXT)
    style.map("TCheckbutton", foreground=[("disabled", DISABLED_TEXT)],
              background=[("active", BACKGROUND)])

    option = _rounded_element(style, "Option", DISABLED_SURFACE, outline=CONTROL_BORDER, radius=6, states=(
        ("disabled", DISABLED_SURFACE, BORDER),
        ("selected focus", SELECTED, ACCENT),
        ("selected", SELECTED, ACCENT),
        ("focus", HOVER, ACCENT),
        ("active", HOVER, CONTROL_BORDER),
    ))
    style.layout("Option.TCheckbutton", [
        (option, {"sticky": "nsew", "children": style.layout("TCheckbutton")}),
    ])
    style.configure("Option.TCheckbutton", padding=(10, 6), foreground=MUTED)
    style.map("Option.TCheckbutton", foreground=[("disabled", DISABLED_TEXT), ("selected", ACCENT_TEXT)])

    group = _rounded_element(style, "ChoiceGroup", SIDEBAR, radius=8)
    style.layout("ChoiceGroup.TFrame", [(group, {"sticky": "nsew", "children": [
        ("Frame.padding", {"sticky": "nsew"}),
    ]})])
    segment = _rounded_element(style, "Segment", SIDEBAR, radius=6, states=(
        ("disabled", DISABLED_SURFACE, None),
        ("selected focus", ACCENT_HOVER, ON_ACCENT),
        ("selected", ACCENT, None),
        ("focus", HOVER, ACCENT),
        ("active", HOVER, None),
    ))
    style.layout("Segment.TRadiobutton", [(segment, {"sticky": "nsew", "children": [
        ("Radiobutton.padding", {"sticky": "nsew", "children": [
            ("Radiobutton.focus", {"sticky": "nsew", "children": [
                ("Radiobutton.label", {"sticky": "nsew"}),
            ]}),
        ]}),
    ]})])
    style.configure("Segment.TRadiobutton", padding=(12, 7), anchor="center", foreground=TEXT)
    style.map("Segment.TRadiobutton", foreground=[("disabled", DISABLED_TEXT), ("selected", ON_ACCENT)])


def configure_menu(style, background, foreground, active_background, active_foreground):
    for option, value in (("background", background), ("foreground", foreground),
                          ("activeBackground", active_background), ("activeForeground", active_foreground)):
        style.master.option_add(f"*Menu.{option}", value)


def configure_theme(style: ttk.Style) -> None:
    family = font.nametofont("TkDefaultFont", root=style.master).actual("family")
    if windows_high_contrast() and "winnative" in style.theme_names():
        style.theme_use("winnative")
        style.configure(".", foreground="SystemWindowText", background="SystemWindow")
        configure_checkbuttons(style)
        style.configure("TCheckbutton", padding=(0, 6))
        for name in ("TEntry", "TCombobox", "TSpinbox"):
            style.configure(name, padding=4, fieldbackground="SystemWindow", foreground="SystemWindowText")
        for name in ("Primary.TButton", "WorkspacePrimary.TButton", "Quiet.TButton", "NavUpdate.TButton", "MenuItem.TButton",
                     "Link.TButton"):
            style.configure(name, padding=(8, 5), foreground="SystemButtonText", background="SystemButtonFace")
        for name in ("Card.TFrame", "Sidebar.TFrame", "Status.TFrame", "ChoiceGroup.TFrame",
                     "Segment.TRadiobutton", "Option.TCheckbutton", "Card.TLabel", "CardMuted.TLabel",
                     "Section.TLabel", "Status.TLabel", "Muted.TLabel", "Alert.TLabel", "Small.TLabel"):
            style.configure(name, foreground="SystemWindowText", background="SystemWindow")
        style.configure("ActionStrip.TFrame", background="SystemWindow", borderwidth=1, relief="solid")
        style.configure("CardTitle.TLabel", font=(family, 12, "bold"))
        for prefix in ("", "Success.", "Warning.", "Error."):
            style.configure(f"{prefix}DiagnosticStatus.TLabel", foreground="SystemWindowText",
                            background="SystemWindow", font=(family, 10))
        style.master.nametowidget(".").configure(background="SystemWindow")
        style.master.option_add("*Toplevel.background", "SystemWindow")
        for option, value in (("background", "SystemWindow"), ("foreground", "SystemWindowText"),
                              ("selectBackground", "SystemHighlight"), ("selectForeground", "SystemHighlightText")):
            style.master.option_add(f"*TCombobox*Listbox.{option}", value)
        style.configure("PageTitle.TLabel", font=(family, FS_TITLE, "bold"))
        style.configure("AppTitle.TLabel", font=(family, 14, "bold"))
        style.configure("PanelTitle.TLabel", font=(family, 12, "bold"))
        for name in ("Workspace.TFrame", "Panel.TFrame", "Workspace.TLabel", "WorkspaceError.TLabel",
                     "WorkspaceTitle.TLabel", "DateSource.TLabel", "DateSourceYear.TLabel", "Panel.TLabel",
                     "Workspace.TLabelframe", "Workspace.TLabelframe.Label", "WorkspaceMuted.TLabel",
                     "WorkspaceGroup.TLabel"):
            style.configure(name, background="SystemWindow", foreground="SystemWindowText")
        style.configure("WorkspaceTitle.TLabel", font=(family, FS_TITLE, "bold"))
        style.configure("WorkspaceGroup.TLabel", font=(family, FS_H2, "bold"))
        style.configure("Workspace.TLabelframe.Label", font=(family, FS_H2, "bold"))
        style.configure("DateSource.TLabel", font=("Segoe UI", FS_NUM, "bold"))
        style.configure("DateSourceYear.TLabel", font=("Segoe UI", FS_H2, "bold"))
        _workspace_styles(style, high_contrast=True)
        for name in ("Nav.TButton", "NavSelected.TButton"):
            style.configure(name, anchor="w", padding=(8, 5))
        style.configure("NavSelected.TButton", font=(family, 11, "bold"))
        style.map("NavSelected.TButton", foreground=[("!disabled", "SystemHighlightText")],
                  background=[("!disabled", "SystemHighlight")])
        for widget in ("Text", "Listbox"):
            for option, value in (("background", "SystemWindow"), ("foreground", "SystemWindowText"),
                                  ("selectBackground", "SystemHighlight"), ("selectForeground", "SystemHighlightText"),
                                  ("highlightThickness", 1), ("highlightColor", "SystemHighlight"),
                                  ("highlightBackground", "SystemWindow")):
                style.master.option_add(f"*{widget}.{option}", value)
        configure_menu(style, "SystemMenu", "SystemMenuText", "SystemHighlight", "SystemHighlightText")
        return
    style.theme_use("clam")
    style.configure(".", font=(family, FS_BODY, "normal"), background=BACKGROUND, foreground=TEXT)
    style.configure("TFrame", background=BACKGROUND)
    style.configure("TLabel", background=BACKGROUND, foreground=TEXT)
    control_padding = px(style.master, SP_3), px(style.master, SP_2)
    _button_style(style, "TButton", SURFACE, TEXT, outline=BORDER, hover=HOVER, pressed=PRESSED,
                  padding=control_padding)
    _flat_button_style(style, "MenuItem.TButton", SURFACE, TEXT, hover=HOVER, pressed=PRESSED,
                       padding=(10, 7), anchor="w")
    _button_style(style, "Primary.TButton", ACCENT, ON_ACCENT, outline=ACCENT,
                  hover=ACCENT_HOVER, pressed=ACCENT_HOVER, padding=control_padding)
    style.configure("Primary.TButton", font=(family, FS_BODY, "bold"))
    style.configure("ActionStrip.TFrame", background=BACKGROUND, bordercolor=BORDER,
                    lightcolor=BORDER, darkcolor=BORDER, borderwidth=1, relief="solid")
    _button_style(style, "Quiet.TButton", BACKGROUND, MUTED, hover=HOVER, pressed=PRESSED, padding=(10, 5))
    _button_style(style, "Link.TButton", SURFACE, TEXT, hover=HOVER, pressed=PRESSED, padding=(0, 4), anchor="w")
    _button_style(style, "Nav.TButton", SIDEBAR, TEXT, hover=HOVER, pressed=SELECTED, padding=(12, 6), anchor="w")
    _button_style(style, "NavSelected.TButton", SELECTED, ACCENT_TEXT, hover=SELECTED, pressed=PRESSED,
                  padding=(12, 6), anchor="w", left_accent=ACCENT)
    style.configure("NavSelected.TButton", font=(family, FS_BODY, "bold"))
    _button_style(style, "NavUpdate.TButton", SELECTED, TEXT, outline=TERRACOTTA, hover=PRESSED, pressed=PRESSED, padding=(10, 3))
    style.configure("NavUpdate.TButton", font=(family, 11, "bold"))
    style.configure("Link.TButton", font=(family, 12, "normal"))

    entry = _rounded_element(style, "Entry", FIELD, outline=INPUT_BORDER, states=(
        ("disabled", DISABLED_SURFACE, BORDER), ("invalid", ERROR_BG, ERROR), ("focus", SURFACE, ACCENT),
    ))
    style.layout("TEntry", [(entry, {"sticky": "nsew", "children": [
        ("Entry.padding", {"sticky": "nsew", "children": [
            ("Entry.textarea", {"sticky": "nsew"}),
        ]}),
    ]})])
    style.configure("TEntry", padding=(px(style.master, SP_2), px(style.master, SP_2)), fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT,
                    selectbackground=SELECTED, selectforeground=TEXT)
    style.map("TEntry", fieldbackground=[("disabled", DISABLED_SURFACE), ("invalid", ERROR_BG), ("focus", SURFACE)],
              foreground=[("disabled", DISABLED_TEXT)])
    for name in ("TCombobox", "TSpinbox"):
        style.configure(name, padding=(9, 6), fieldbackground=FIELD, foreground=TEXT,
                        insertcolor=TEXT, background=SURFACE, arrowcolor=TEXT,
                        selectbackground=SELECTED, selectforeground=TEXT,
                        bordercolor=INPUT_BORDER, lightcolor=INPUT_BORDER, darkcolor=INPUT_BORDER)
        style.map(name, fieldbackground=[("disabled", DISABLED_SURFACE), ("focus", SURFACE), ("readonly", FIELD)],
                  foreground=[("disabled", MUTED)], bordercolor=[("invalid", ERROR), ("focus", ACCENT)])
    style.configure("TNotebook", background=BACKGROUND, bordercolor=BORDER,
                    lightcolor=BORDER, darkcolor=BORDER)
    style.configure("TNotebook.Tab", padding=(12, 7), background=BACKGROUND, foreground=TEXT,
                    bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER)
    style.map("TNotebook.Tab", background=[("selected", SELECTED), ("active", HOVER)],
              foreground=[("disabled", MUTED), ("selected", ACCENT)])
    style.configure("TMenubutton", padding=(10, 6), background=SURFACE, foreground=TEXT,
                    arrowcolor=TEXT, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER)
    style.map("TMenubutton", background=[("active", HOVER)], foreground=[("disabled", MUTED)],
              bordercolor=[("focus", ACCENT)])
    style.configure("TLabelframe", bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, borderwidth=1, relief="solid")
    style.configure("TLabelframe.Label", foreground=TEXT, font=(family, 10, "bold"))
    style.configure("TRadiobutton", padding=(0, 3), indicatorbackground=SURFACE, indicatorforeground=TEXT)
    _choice_styles(style)
    style.map("TRadiobutton", background=[("active", BACKGROUND)])
    style.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, rowheight=30,
                    bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER)
    style.configure("Treeview.Heading", background=SIDEBAR, foreground=MUTED, padding=(8, 6),
                    font=(family, 10, "normal"), bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, relief="flat")
    style.map("Treeview", background=[("selected", SELECTED)], foreground=[("selected", TEXT)])
    style.configure("TProgressbar", background=ACCENT, troughcolor=SIDEBAR, borderwidth=0,
                    bordercolor=BACKGROUND, lightcolor=ACCENT, darkcolor=ACCENT)
    style.configure("TSeparator", background=BORDER, lightcolor=BORDER, darkcolor=BORDER)
    style.configure("TScrollbar", background=CONTROL_BORDER, troughcolor=BACKGROUND, bordercolor=BACKGROUND,
                    lightcolor=CONTROL_BORDER, darkcolor=CONTROL_BORDER, arrowcolor=MUTED, arrowsize=10)
    style.configure("PageTitle.TLabel", font=(family, FS_TITLE, "bold"))
    style.configure("Hero.TLabel", font=(family, 22, "bold"))
    style.configure("PanelTitle.TLabel", font=(family, 12, "bold"))
    style.configure("Muted.TLabel", foreground=MUTED)
    style.configure("Alert.TLabel", foreground=ERROR)
    style.configure("Small.TLabel", foreground=MUTED, font=(family, FS_CAPTION, "normal"))
    style.configure("Sidebar.TFrame", background=SIDEBAR)
    style.configure("AppTitle.TLabel", background=SIDEBAR, foreground=TEXT, font=(family, 14, "bold"))
    style.configure("Section.TLabel", background=SIDEBAR, foreground=SUBTLE_TEXT, font=(family, FS_CAPTION, "normal"))
    card = _rounded_element(style, "Card", SURFACE, outline=BORDER, horizontal_rules=True)
    style.layout("Card.TFrame", [(card, {"sticky": "nsew", "children": [
        ("Frame.padding", {"sticky": "nsew"}),
    ]})])
    style.configure("Card.TFrame", background=SURFACE)
    # 分组框面积大，圆角贴图在首次绘制时要平铺；改用 clam 自带的 1 px 描边，
    # 与 mac 版观感一致且绘制成本更低。
    style.layout("TLabelframe", [("Labelframe.border", {"sticky": "nsew", "children": [
        ("Frame.padding", {"sticky": "nsew"}),
    ]})])
    style.configure("Card.TLabel", background=SURFACE)
    style.configure("CardMuted.TLabel", background=SURFACE, foreground=MUTED, font=(family, 10, "normal"))
    style.configure("CardTitle.TLabel", background=SURFACE, font=(family, 12, "bold"))
    style.configure("DiagnosticStatus.TLabel", font=(family, 10, "normal"), foreground=MUTED)
    for name, color in (("Success", SUCCESS), ("Warning", WARNING), ("Error", ERROR)):
        style.configure(f"{name}.DiagnosticStatus.TLabel", foreground=color)
    style.configure("Status.TLabel", background=BACKGROUND, foreground=MUTED, font=(family, 10, "normal"))
    style.configure("Status.TFrame", background=BACKGROUND)
    style.master.nametowidget(".").configure(background=BACKGROUND)
    style.master.option_add("*Toplevel.background", BACKGROUND)
    for option, value in (("background", SURFACE), ("foreground", TEXT),
                          ("selectBackground", SELECTED), ("selectForeground", TEXT)):
        style.master.option_add(f"*TCombobox*Listbox.{option}", value)
    for widget in ("Text", "Listbox"):
        for option, value in (("background", SURFACE), ("foreground", TEXT),
                              ("selectBackground", SELECTED), ("selectForeground", TEXT),
                              ("highlightThickness", 1), ("highlightColor", ACCENT),
                              ("highlightBackground", BORDER), ("font", (family, 11, "normal"))):
            style.master.option_add(f"*{widget}.{option}", value)
    configure_menu(style, SURFACE, TEXT, SELECTED, TEXT)
    style.configure("Workspace.TFrame", background=BACKGROUND)
    style.configure("Panel.TFrame", background=SURFACE)
    style.configure("PanelTitle.TLabel", background=SURFACE, foreground=TEXT)
    style.configure("Workspace.TLabel", background=BACKGROUND, foreground=TEXT)
    style.configure("WorkspaceMuted.TLabel", background=BACKGROUND, foreground=MUTED,
                    font=(family, FS_BODY, "normal"))
    style.configure("WorkspaceGroup.TLabel", background=BACKGROUND, foreground=TEXT,
                    font=(family, FS_H2, "bold"))
    style.configure("WorkspaceError.TLabel", background=BACKGROUND, foreground=ERROR)
    style.configure("WorkspaceTitle.TLabel", background=BACKGROUND, foreground=TEXT,
                    font=(family, FS_TITLE, "bold"))
    style.configure("DateSource.TLabel", background=BACKGROUND, foreground=TEXT,
                    font=("Segoe UI", FS_NUM, "bold"))
    style.configure("DateSourceYear.TLabel", background=BACKGROUND, foreground=TEXT,
                    font=("Segoe UI", FS_H2, "bold"))
    style.configure("Workspace.TLabelframe", background=SURFACE, bordercolor=BORDER,
                    lightcolor=BORDER, darkcolor=BORDER)
    style.configure("Workspace.TLabelframe.Label", background=SURFACE, foreground=TEXT,
                    font=(family, FS_H2, "bold"))
    style.configure("Panel.TLabel", background=SURFACE, foreground=MUTED)
    style.layout("WorkspacePrimary.TButton", style.layout("Primary.TButton"))
    style.configure("WorkspacePrimary.TButton", **style.configure("Primary.TButton"))
    style.map("WorkspacePrimary.TButton", **style.map("Primary.TButton"))
    _workspace_styles(style, high_contrast=False)
