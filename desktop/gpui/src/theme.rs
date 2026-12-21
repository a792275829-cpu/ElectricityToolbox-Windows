//! Dynamic light/dark palette synced 1:1 with macOS `gpui-pilot/src/view.rs`
//! and Windows Chinese font stack (`Microsoft YaHei UI` + `Cascadia Mono`).
use gpui_kit::component::theme::{Theme, ThemeMode};
use gpui_kit::{prelude::*, *};
use jiff::{civil::Date, Span};

pub const UI_FONT_FAMILY: &str = "Microsoft YaHei UI";
pub const MONO_FONT_FAMILY: &str = "Cascadia Mono";
pub const DEFAULT_WINDOW_W: f32 = 1440.0;
pub const DEFAULT_WINDOW_H: f32 = 820.0;
pub const MIN_WINDOW_W: f32 = 900.0;
pub const MIN_WINDOW_H: f32 = 600.0;

#[derive(Clone, Copy)]
pub struct Palette {
    pub surface: u32,
    pub sidebar: u32,
    pub subtle: u32,
    pub border: u32,
    pub strong: u32,
    pub border_subtle: u32,
    pub hover: u32,
    pub muted: u32,
    pub text: u32,
    pub secondary: u32,
    pub accent: u32,
    pub accent_hover: u32,
    pub selection: u32,
    pub on_accent: u32,
    pub danger: u32,
    pub success: u32,
    pub warning: u32,
    pub shade: u32,
}

impl Palette {
    pub fn is_dark(window: &Window) -> bool {
        matches!(
            window.appearance(),
            WindowAppearance::Dark | WindowAppearance::VibrantDark
        )
    }

    pub fn new(window: &Window) -> Self {
        Self::from_dark(Self::is_dark(window))
    }

    pub fn from_dark(dark: bool) -> Self {
        if dark {
            Self {
                surface: 0x1b222a,
                sidebar: 0x171d24,
                subtle: 0x202832,
                border: 0x2a3644,
                strong: 0x46586b,
                border_subtle: 0x222c37,
                hover: 0x283340,
                muted: 0x8498aa,
                text: 0xe6eef5,
                secondary: 0xb8c9d8,
                accent: 0x68b0e8,
                accent_hover: 0x8bc4f0,
                selection: 0x1f3547,
                on_accent: 0x0d2233,
                danger: 0xfda29b,
                success: 0x86efac,
                warning: 0xfcd34d,
                shade: 0x00000085,
            }
        } else {
            Self {
                surface: 0xffffff,
                sidebar: 0xf1f4f8,
                subtle: 0xf3f6f9,
                border: 0xe1e7ee,
                strong: 0xc4cfdb,
                border_subtle: 0xedf1f6,
                hover: 0xeaedf2,
                muted: 0x6c7c8c,
                text: 0x16202a,
                secondary: 0x485868,
                accent: 0x1d567e,
                accent_hover: 0x164465,
                selection: 0xe4eff8,
                on_accent: 0xffffff,
                danger: 0xb42318,
                success: 0x166534,
                warning: 0x92400e,
                shade: 0x0f172a33,
            }
        }
    }
}

pub fn sync_theme(window: &Window, cx: &mut App) {
    let dark = Palette::is_dark(window);
    let mode = if dark {
        ThemeMode::Dark
    } else {
        ThemeMode::Light
    };
    let p = Palette::from_dark(dark);
    Theme::change(mode, None, cx);
    let theme = Theme::global_mut(cx);
    theme.font_family = SharedString::from(UI_FONT_FAMILY);
    theme.font_size = px(13.0);
    theme.mono_font_family = SharedString::from(MONO_FONT_FAMILY);
    theme.mono_font_size = px(11.5);
    theme.radius = px(8.0);
    theme.radius_lg = px(11.0);
    theme.shadow = false;

    let c = &mut theme.colors;
    c.background = rgb(p.surface).into();
    c.foreground = rgb(p.text).into();
    c.muted = rgb(p.subtle).into();
    c.muted_foreground = rgb(p.muted).into();
    c.border = rgb(p.border).into();
    c.input = rgb(p.border).into();
    c.ring = rgb(p.accent).into();
    c.primary = rgb(p.accent).into();
    c.primary_hover = rgb(p.accent_hover).into();
    c.primary_active = rgb(p.accent_hover).into();
    c.primary_foreground = rgb(p.on_accent).into();
    c.button_primary = rgb(p.accent).into();
    c.button_primary_hover = rgb(p.accent_hover).into();
    c.button_primary_active = rgb(p.accent_hover).into();
    c.button_primary_foreground = rgb(p.on_accent).into();
    c.secondary = rgb(p.subtle).into();
    c.secondary_hover = rgb(p.hover).into();
    c.secondary_active = rgb(p.hover).into();
    c.secondary_foreground = rgb(p.text).into();
    c.button = rgb(p.surface).into();
    c.button_hover = rgb(p.hover).into();
    c.button_active = rgb(p.hover).into();
    c.button_foreground = rgb(p.text).into();
    c.accent = rgb(p.selection).into();
    c.accent_foreground = rgb(p.accent).into();
    c.sidebar = rgb(p.sidebar).into();
    c.sidebar_foreground = rgb(p.text).into();
    c.sidebar_border = rgb(p.border).into();
    c.sidebar_accent = rgb(p.selection).into();
    c.sidebar_accent_foreground = rgb(p.accent).into();
    c.danger = rgb(p.danger).into();
    c.danger_foreground = rgb(p.on_accent).into();
    c.success = rgb(p.success).into();
    c.warning = rgb(p.warning).into();
    c.info = rgb(p.accent).into();
}

pub fn column() -> Div {
    div().flex().flex_col()
}

pub fn line() -> Div {
    div().flex().items_center()
}

pub fn button(
    id: impl Into<ElementId>,
    label: impl Into<SharedString>,
    p: Palette,
    primary: bool,
    disabled: bool,
) -> Stateful<Div> {
    let label = label.into();
    control(id, label.clone(), p, primary, disabled).child(label)
}

pub fn control(
    id: impl Into<ElementId>,
    label: SharedString,
    p: Palette,
    primary: bool,
    disabled: bool,
) -> Stateful<Div> {
    let primary = primary && !disabled;
    let color = if primary {
        p.on_accent
    } else if disabled {
        p.muted
    } else {
        p.text
    };
    line()
        .id(id)
        .h(px(32.))
        .px(px(11.))
        .justify_center()
        .rounded(px(8.))
        .border_1()
        .bg(rgb(if primary {
            p.accent
        } else if disabled {
            p.subtle
        } else {
            p.surface
        }))
        .border_color(rgb(if primary { p.accent } else { p.border }))
        .text_color(rgb(color))
        .font_weight(FontWeight::MEDIUM)
        .line_height(px(16.))
        .text_size(px(13.))
        .aria_label(label)
        .when(!disabled, |button| {
            button
                .cursor_pointer()
                .focusable()
                .tab_stop(true)
                .role(Role::Button)
                .focus_visible(|style| style.border_color(rgb(p.accent)))
                .hover(|style| style.bg(rgb(if primary { p.accent_hover } else { p.hover })))
        })
}

pub fn quiet(
    id: impl Into<ElementId>,
    label: impl Into<SharedString>,
    p: Palette,
    disabled: bool,
) -> Stateful<Div> {
    button(id, label, p, false, disabled)
        .border_color(rgba(0x00000000))
        .bg(rgba(0x00000000))
        .text_color(rgb(if disabled { p.muted } else { p.secondary }))
}

pub fn icon(path: &str, color: u32) -> impl IntoElement {
    let svg = format!(
        r#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="black" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="{path}"/></svg>"#
    );
    gpui_kit::component::Icon::default()
        .data(svg.as_bytes())
        .size(px(14.))
        .text_color(rgb(color))
}

pub fn shortcut(label: &'static str, color: u32, background: u32) -> Div {
    div()
        .px_1()
        .rounded(px(4.))
        .text_size(px(10.5))
        .line_height(px(15.))
        .bg(rgba(background))
        .text_color(rgb(color))
        .child(label)
}

pub fn overlay(p: Palette) -> Stateful<Div> {
    line()
        .absolute()
        .inset_0()
        .id("modal-overlay")
        .occlude()
        .justify_center()
        .bg(rgba(p.shade))
}

pub fn shift_date(date: &str, days: i64) -> String {
    date.parse::<Date>()
        .ok()
        .and_then(|date| date.checked_add(Span::new().days(days)).ok())
        .map(|date| date.to_string())
        .unwrap_or_default()
}
