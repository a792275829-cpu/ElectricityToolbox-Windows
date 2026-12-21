//! Dual-month date picker synced 1:1 with macOS `gpui-pilot/src/dates.rs`.
use super::*;
use crate::theme::{button, column, line, quiet, Palette};
use gpui_kit::component::input::Input;
use jiff::{civil::Date, Span, ZonedDateTime};

pub struct DatePicker {
    fields: Vec<Entity<InputState>>,
    side: usize,
    draft: Option<Date>,
    months: [Date; 2],
    cursor: Date,
    cursor_side: usize,
    keyboard: bool,
    linked: bool,
    optional: bool,
    end_only: bool,
}

fn month(date: Date, delta: i64) -> Date {
    let first = date.with().day(1).build().unwrap_or(date);
    first
        .checked_add(Span::new().months(delta))
        .unwrap_or(first)
}

fn day(date: Date, delta: i64) -> Date {
    date.checked_add(Span::new().days(delta)).unwrap_or(date)
}

fn picked_dates(
    date: Date,
    draft: Option<Date>,
    editing_end: bool,
    end_only: bool,
    today: bool,
) -> (Option<String>, String) {
    if today {
        return (Some(date.to_string()), date.to_string());
    }
    if editing_end {
        return (None, date.to_string());
    }
    if end_only {
        return (Some(String::new()), date.to_string());
    }
    let first = draft.unwrap_or(date);
    (
        Some(first.min(date).to_string()),
        first.max(date).to_string(),
    )
}

impl Pilot {
    pub(crate) fn bind_date(
        input: &Entity<InputState>,
        window: &Window,
        cx: &mut Context<Self>,
    ) -> Subscription {
        cx.subscribe_in(
            input,
            window,
            |view, input, event: &InputEvent, window, cx| match event {
                InputEvent::Change => {
                    let id = input.entity_id();
                    view.date_errors.remove(&id);
                    if view
                        .date_picker
                        .as_ref()
                        .is_some_and(|picker| picker.fields.contains(input))
                    {
                        view.date_picker = None;
                    }
                    cx.notify();
                }
                InputEvent::Blur => {
                    let raw = input.read(cx).value().to_string();
                    if raw.trim().is_empty() || raw.parse::<Date>().is_ok() {
                        return;
                    }
                    let input = input.clone();

                    view.call(
                        "ui.date.normalize",
                        json!({"value": raw}),
                        window,
                        cx,
                        move |view, result, window, cx| {
                            if input.read(cx).value().as_ref() != raw {
                                return;
                            }
                            match result {
                                Ok(value) => input.update(cx, |input, cx| {
                                    input.set_value(text(&value), window, cx)
                                }),
                                Err(error) => {
                                    view.date_errors.insert(input.entity_id(), error);
                                }
                            }
                        },
                    );
                }
                _ => {}
            },
        )
    }

    pub(crate) fn dates_row(
        &self,
        label: &str,
        fields: &[Entity<InputState>],
        optional: bool,
        p: Palette,
        cx: &Context<Self>,
    ) -> Div {
        let disabled = self.busy() || self.backend.is_disconnected();
        let mut row = line().gap_2().flex_wrap().min_w_0();
        let mut errors = Vec::new();
        for (side, input) in fields.iter().enumerate() {
            if side == 1 {
                row = row.child("至");
            }
            let picker = self
                .date_picker
                .as_ref()
                .filter(|picker| picker.side == side && picker.fields.get(side) == Some(input));
            let fields = fields.to_vec();
            let focused = input.read(cx).focus_handle(cx).clone();
            let error = self.date_errors.get(&input.entity_id());
            if let Some(error) = error {
                errors.push(error.clone());
            }

            let name = match (fields.len(), side) {
                (1, _) => label.to_owned(),
                (_, 0) => format!("{label} 开始日期"),
                _ => format!("{label} 结束日期"),
            };
            row = row.child(
                column()
                    .relative()
                    .w(px(if fields.len() == 1 { 152. } else { 126. }))
                    .child(
                        line()
                            .id(("date-field", input.entity_id()))
                            .h(px(32.))
                            .rounded(px(8.))
                            .border_1()
                            .track_focus(&focused)
                            .border_color(rgb(if error.is_some() { p.danger } else { p.border }))
                            .bg(rgb(p.subtle))
                            .focus(|style| style.border_color(rgb(p.accent)).bg(rgb(p.surface)))
                            .child(
                                Input::new(input)
                                    .appearance(false)
                                    .aria_label(name)
                                    .disabled(disabled),
                            )
                            .when(!disabled, |field| {
                                field.on_click(cx.listener(move |view, _, _, cx| {
                                    view.show_dates(fields.clone(), side, optional, cx);
                                }))
                            }),
                    )
                    .when_some(picker, |field, picker| {
                        field.child(
                            div().absolute().left_0().top(px(35.)).child(deferred(
                                anchored()
                                    .snap_to_window_with_margin(px(8.))
                                    .child(self.calendar_panel(picker, p, cx)),
                            )),
                        )
                    }),
            );
        }
        if fields.len() == 2 {
            let start = fields[0].read(cx).value().parse::<Date>();
            let end = fields[1].read(cx).value().parse::<Date>();
            if matches!((start, end), (Ok(start), Ok(end)) if start > end) {
                errors.push("结束日期不能早于开始日期。".into());
            }
        }
        column()
            .gap_1()
            .child(row)
            .children(errors.into_iter().map(|error| {
                div()
                    .id("date-error")
                    .role(Role::Alert)
                    .text_size(px(11.5))
                    .text_color(rgb(p.danger))
                    .child(error)
            }))
    }

    fn show_dates(
        &mut self,
        fields: Vec<Entity<InputState>>,
        side: usize,
        optional: bool,
        cx: &mut Context<Self>,
    ) {
        if self
            .date_picker
            .as_ref()
            .is_some_and(|picker| picker.side == side && picker.fields == fields)
        {
            return;
        }
        let first = fields[0].read(cx).value().parse::<Date>().ok();
        let selected = fields[side]
            .read(cx)
            .value()
            .parse::<Date>()
            .ok()
            .or(first)
            .unwrap_or_else(|| ZonedDateTime::now().date());
        self.date_picker = Some(DatePicker {
            fields,
            side,
            draft: if side == 0 { None } else { first },
            months: [month(selected, 0), month(selected, 1)],
            cursor: selected,
            cursor_side: 0,
            keyboard: false,
            linked: self.date_linked,
            optional,
            end_only: false,
        });
        cx.notify();
    }

    pub(crate) fn date_key(
        &mut self,
        key: &str,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> bool {
        if key == "escape" && self.date_picker.take().is_some() {
            cx.notify();
            return true;
        }
        if let Some(picker) = &mut self.date_picker {
            if key == "down" && !picker.keyboard {
                picker.keyboard = true;
                cx.notify();
                return true;
            }
            if picker.keyboard {
                if key == "enter" || key == "space" {
                    let date = picker.cursor;
                    self.pick_date(date, false, window, cx);
                    return true;
                }
                let delta = match key {
                    "left" => -1,
                    "right" => 1,
                    "up" => -7,
                    "down" => 7,
                    _ => return false,
                };
                picker.cursor = day(picker.cursor, delta);
                let start = month(picker.cursor, 0);
                if let Some(side) = picker.months.iter().position(|&month| month == start) {
                    picker.cursor_side = side;
                } else {
                    picker.months[picker.cursor_side] = start;
                    if picker.linked {
                        picker.months[1 - picker.cursor_side] =
                            month(start, if picker.cursor_side == 0 { 1 } else { -1 });
                    }
                }
                cx.notify();
                return true;
            }
            if key == "enter" {
                self.date_picker = None;
                cx.notify();
                return true;
            }
        }
        if key != "down" || self.busy() {
            return false;
        }
        let optional = matches!(self.current.as_str(), "power-benefit" | "transaction-info");
        let groups = if self.current == ONLINE {
            vec![self.dates.to_vec()]
        } else {
            self.forms.date_groups(&self.current)
        };
        for fields in groups {
            if let Some(side) = fields
                .iter()
                .position(|input| input.read(cx).focus_handle(cx).is_focused(window))
            {
                self.show_dates(fields, side, optional, cx);
                if let Some(picker) = &mut self.date_picker {
                    picker.keyboard = true;
                }
                return true;
            }
        }
        false
    }

    fn pick_date(&mut self, date: Date, today: bool, window: &mut Window, cx: &mut Context<Self>) {
        let Some(mut picker) = self.date_picker.take() else {
            return;
        };
        let range = picker.fields.len() == 2;
        if range && picker.side == 0 && !today && picker.draft.is_none() && !picker.end_only {
            picker.draft = Some(date);
            picker.cursor = day(date, 1);
            self.date_picker = Some(picker);
            cx.notify();
            return;
        }
        let (start, end) =
            picked_dates(date, picker.draft, picker.side == 1, picker.end_only, today);
        for field in &picker.fields {
            self.date_errors.remove(&field.entity_id());
        }
        if let Some(start) = start {
            picker.fields[0].update(cx, |input, cx| input.set_value(start, window, cx));
        }
        if range {
            picker.fields[1].update(cx, |input, cx| input.set_value(end, window, cx));
        }
        picker.fields[picker.side]
            .read(cx)
            .focus_handle(cx)
            .focus(window, cx);
        cx.notify();
    }

    fn calendar_panel(&self, picker: &DatePicker, p: Palette, cx: &Context<Self>) -> Stateful<Div> {
        let range = picker.fields.len() == 2;
        let selecting_end = picker.side == 1 || picker.draft.is_some() || picker.end_only;
        let mut months = line().items_start().gap(px(18.));
        for side in 0..picker.fields.len() {
            let current = picker.months[side];
            let mut nav = line().gap_1();
            for (index, (delta, glyph)) in [(-12, "«"), (-1, "‹"), (1, "›"), (12, "»")]
                .into_iter()
                .enumerate()
            {
                if index == 2 {
                    nav = nav.child(
                        div()
                            .flex_1()
                            .text_center()
                            .font_weight(FontWeight::SEMIBOLD)
                            .child(format!("{}年{}月", current.year(), current.month())),
                    );
                }
                nav = nav.child(
                    quiet(("calendar-nav", side * 4 + index), glyph, p, false)
                        .h(px(26.))
                        .px(px(7.))
                        .on_click(cx.listener(move |view, _, _, cx| {
                            if let Some(picker) = &mut view.date_picker {
                                picker.months[side] = month(picker.months[side], delta);
                                if picker.linked {
                                    picker.months[1 - side] =
                                        month(picker.months[side], if side == 0 { 1 } else { -1 });
                                }
                            }
                            cx.notify();
                        })),
                );
            }
            let mut grid = column().gap(px(3.));
            grid = grid.child(line().gap(px(3.)).children(
                ["一", "二", "三", "四", "五", "六", "日"].map(|name| {
                    div()
                        .flex_1()
                        .text_center()
                        .text_color(rgb(p.muted))
                        .py_1()
                        .child(name)
                }),
            ));
            let offset = i64::from(current.weekday().to_monday_zero_offset());
            let start = picker
                .draft
                .or_else(|| picker.fields[0].read(cx).value().parse().ok());
            let end = (!selecting_end && range)
                .then(|| picker.fields[1].read(cx).value().parse::<Date>().ok())
                .flatten();
            for week in 0..6 {
                let mut row = line().gap(px(3.));
                for weekday in 0..7 {
                    let date = day(current, week * 7 + weekday - offset);
                    let selected = Some(date) == start || Some(date) == end;
                    let between = start
                        .zip(end)
                        .is_some_and(|(start, end)| start < date && date < end);
                    row = row.child(
                        button(
                            (
                                "calendar-day",
                                (side as i64 * 42 + week * 7 + weekday) as usize,
                            ),
                            date.day().to_string(),
                            p,
                            selected,
                            false,
                        )
                        .aria_label(format!("{}侧 {date}", if side == 0 { "左" } else { "右" }))
                        .flex_1()
                        .h(px(28.))
                        .px_0()
                        .border_0()
                        .rounded(px(5.))
                        .when(!selected && date.month() != current.month(), |cell| {
                            cell.text_color(rgb(p.muted))
                        })
                        .when(between, |cell| cell.bg(rgb(p.selection)))
                        .when(
                            picker.keyboard && picker.cursor == date && picker.cursor_side == side,
                            |cell| cell.border_1().border_color(rgb(p.accent)),
                        )
                        .on_click(cx.listener(
                            move |view, _, window, cx| view.pick_date(date, false, window, cx),
                        )),
                    );
                }
                grid = grid.child(row);
            }
            months = months.child(column().w(px(285.)).gap(px(10.)).child(nav).child(grid));
        }
        column()
            .id("date-picker")
            .role(Role::Dialog)
            .aria_label(if range {
                "选择日期范围"
            } else {
                "选择日期"
            })
            .occlude()
            .p_3()
            .gap(px(6.))
            .text_size(px(12.))
            .bg(rgb(p.surface))
            .border_1()
            .border_color(rgb(p.strong))
            .rounded(px(11.))
            .shadow_lg()
            .on_mouse_down_out(cx.listener(|view, _, _, cx| {
                view.date_picker = None;
                cx.notify();
            }))
            .child(months)
            .when(range, |panel| {
                panel.child(
                    line()
                        .mt(px(2.))
                        .pt(px(5.))
                        .border_t_1()
                        .border_color(rgb(p.border))
                        .justify_between()
                        .text_color(rgb(p.muted))
                        .child(if selecting_end {
                            "请选择结束日期"
                        } else {
                            "请选择开始日期"
                        })
                        .child(
                            quiet(
                                "link-calendars",
                                if picker.linked {
                                    "☑ 翻月联动"
                                } else {
                                    "☐ 翻月联动"
                                },
                                p,
                                false,
                            )
                            .on_click(cx.listener(|view, _, _, cx| {
                                if let Some(picker) = &mut view.date_picker {
                                    picker.linked = !picker.linked;
                                    view.date_linked = picker.linked;
                                }
                                cx.notify();
                            })),
                        ),
                )
            })
            .when(range && picker.optional && !selecting_end, |panel| {
                panel.child(
                    button("end-only", "仅选结束日期", p, false, false).on_click(cx.listener(
                        |view, _, _, cx| {
                            if let Some(picker) = &mut view.date_picker {
                                picker.end_only = true;
                            }
                            cx.notify();
                        },
                    )),
                )
            })
            .child(
                button(
                    "date-today",
                    if range {
                        "起止均设为今天"
                    } else {
                        "今天"
                    },
                    p,
                    false,
                    false,
                )
                .on_click(cx.listener(|view, _, window, cx| {
                    view.pick_date(ZonedDateTime::now().date(), true, window, cx)
                })),
            )
    }
}

#[cfg(test)]
mod tests {
    use super::{picked_dates, Date};

    #[test]
    fn a_new_range_orders_reverse_clicks_but_editing_the_end_preserves_the_start() {
        let first = Date::new(2026, 12, 20).unwrap();
        let second = Date::new(2026, 11, 25).unwrap();
        let sorted = picked_dates(second, Some(first), false, false, false);
        assert_eq!(sorted, (Some("2026-11-25".into()), "2026-12-20".into()));
        let edit = picked_dates(second, Some(first), true, false, false);
        assert_eq!(edit, (None, "2026-11-25".into()));
    }

    #[test]
    fn choosing_an_open_start_clears_it_and_today_fills_both_fields() {
        let day = Date::new(2026, 12, 20).unwrap();
        let end_only = picked_dates(day, None, false, true, false);
        assert_eq!(end_only, (Some(String::new()), "2026-12-20".into()));
        let today = picked_dates(day, None, true, false, true);
        assert_eq!(today, (Some("2026-12-20".into()), "2026-12-20".into()));
    }
}
