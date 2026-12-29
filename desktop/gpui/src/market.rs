//! Market-report manual supplement editor synced 1:1 with macOS `gpui-pilot/src/market.rs`.
use super::*;
use crate::theme::{button, column, line, overlay, shift_date, Palette};
use gpui_kit::component::input::Input;
use unicode_normalization::UnicodeNormalization;

const PERIODS: [(&str, &str); 2] = [("day_ahead", "日前市场"), ("realtime", "实时市场")];
const COLUMNS: [&str; 2] = ["value", "comparison"];

pub struct MarketEditor {
    fields: Vec<Value>,
    cells: [Vec<[Entity<InputState>; 2]>; 2],
    period: usize,
    initial: Value,
    paste: Option<(Value, Value)>,
    revision: u64,
    preview: Value,
    error: String,
    status: String,
    saving: bool,
    confirming: bool,
    scroll: ScrollHandle,
    _subscriptions: Vec<Subscription>,
}

impl MarketEditor {
    fn new(
        fields: Vec<Value>,
        initial: Value,
        date: &str,
        window: &mut Window,
        cx: &mut Context<Pilot>,
    ) -> Self {
        let mut subscriptions = Vec::new();
        let cells = std::array::from_fn(|period| {
            fields
                .iter()
                .map(|field| {
                    let key = text(&field["key"]);
                    std::array::from_fn(|col| {
                        let raw = &initial[PERIODS[period].0][key][COLUMNS[col]];
                        let cell =
                            cx.new(|cx| InputState::new(window, cx).default_value(cell_text(raw)));
                        subscriptions.push(cx.subscribe_in(
                            &cell,
                            window,
                            |view, _, event: &InputEvent, window, cx| {
                                if matches!(event, InputEvent::Change) && view.editor.is_some() {
                                    view.preview_market(false, window, cx);
                                }
                            },
                        ));
                        cell
                    })
                })
                .collect()
        });
        let mut editor = Self {
            fields,
            cells,
            period: 0,
            initial,
            paste: None,
            revision: 0,
            preview: Value::Null,
            error: String::new(),
            status: String::new(),
            saving: false,
            confirming: false,
            scroll: ScrollHandle::default(),
            _subscriptions: subscriptions,
        };
        editor.initial = editor.data(date, cx);
        editor
    }

    fn data(&self, date: &str, cx: &App) -> Value {
        let mut data = json!({"report_date": date, "day_ahead": {}, "realtime": {}});
        for (period, cells) in self.cells.iter().enumerate() {
            for (row, inputs) in cells.iter().enumerate() {
                for (col, input) in inputs.iter().enumerate() {
                    let val = input.read(cx).value();
                    let value = val.trim();
                    if !value.is_empty() {
                        data[PERIODS[period].0][text(&self.fields[row]["key"])][COLUMNS[col]] =
                            json!(value);
                    }
                }
            }
        }
        data
    }

    fn set(
        &self,
        row: usize,
        col: usize,
        value: &str,
        window: &mut Window,
        cx: &mut Context<Pilot>,
    ) {
        self.cells[self.period][row][col].update(cx, |cell, cx| cell.set_value(value, window, cx));
    }

    fn replace_period(&self, before: &Value, window: &mut Window, cx: &mut Context<Pilot>) {
        for (row, field) in self.fields.iter().enumerate() {
            for (col, kind) in COLUMNS.iter().enumerate() {
                let value = text(&before[PERIODS[self.period].0][text(&field["key"])][kind]);
                self.set(row, col, value, window, cx);
            }
        }
    }

    fn focused(&self, window: &Window, cx: &App) -> Option<(usize, usize)> {
        self.cells[self.period]
            .iter()
            .enumerate()
            .find_map(|(row, cells)| {
                cells
                    .iter()
                    .position(|cell| cell.read(cx).focus_handle(cx).is_focused(window))
                    .map(|col| (row, col))
            })
    }
}

fn cell_text(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(value) => value.clone(),
        value => value.to_string(),
    }
}

fn paste_matrix(text: &str) -> Option<Vec<Vec<String>>> {
    text.contains(['\t', '\r', '\n']).then(|| {
        text.trim_end_matches(['\r', '\n'])
            .replace("\r\n", "\n")
            .replace('\r', "\n")
            .split('\n')
            .map(|row| {
                row.split('\t')
                    .map(|cell| {
                        let value: String = cell
                            .nfkc()
                            .filter(|c| *c != ',' && !c.is_whitespace())
                            .map(|c| {
                                if matches!(c, '−' | '‒' | '–') {
                                    '-'
                                } else {
                                    c
                                }
                            })
                            .collect();
                        if matches!(value.as_str(), "-" | "--" | "—" | "——" | "/") {
                            String::new()
                        } else {
                            value
                        }
                    })
                    .collect()
            })
            .collect()
    })
}

impl Pilot {
    pub fn open_editor(&mut self, window: &Window, cx: &mut Context<Self>) {
        if self.report_date.is_empty() {
            self.error = "请先选择 D 日收益表，报告日期将自动识别。".into();
            cx.notify();
            return;
        }
        let report_date = self.report_date.clone();
        self.call(
            "ui.market.fields",
            json!({}),
            window,
            cx,
            move |view, result, window, cx| {
                if view.current != REPORT
                    || view.report_date != report_date
                    || view.editor.is_some()
                {
                    return;
                }
                match result {
                    Ok(fields) => {
                        view.editor = Some(MarketEditor::new(
                            rows(&fields).to_vec(),
                            view.manual.clone(),
                            &view.report_date,
                            window,
                            cx,
                        ));
                        view.error.clear();
                        view.preview_market(true, window, cx);
                    }
                    Err(error) => view.error = error,
                }
            },
        );
    }

    fn preview_market(&mut self, immediate: bool, window: &mut Window, cx: &mut Context<Self>) {
        let Some(editor) = self.editor.as_mut() else {
            return;
        };
        let data = editor.data(&self.report_date, cx);
        if editor
            .paste
            .as_ref()
            .is_some_and(|(_, expected)| *expected != data)
        {
            editor.paste = None;
            editor.status.clear();
        }
        editor.revision += 1;
        let revision = editor.revision;
        let date = self.report_date.clone();
        let service = self.backend.clone();
        cx.spawn_in(window, async move |view, cx| {
            if !immediate {
                cx.background_executor()
                    .timer(std::time::Duration::from_millis(180))
                    .await;
            }
            let current = view.update_in(cx, |view, _, _| {
                view.editor.as_ref().is_some_and(|e| e.revision == revision)
            });
            if !current.unwrap_or(false) {
                return;
            }
            let result = cx
                .background_spawn(async move {
                    service.request("ui.market.preview", json!({"date": date, "data": data}))
                })
                .await;
            let _ = view.update_in(cx, |view, _, cx| {
                if let Some(editor) = view.editor.as_mut().filter(|e| e.revision == revision) {
                    match result {
                        Ok(preview) => {
                            editor.preview = preview;
                            editor.error.clear();
                        }
                        Err(error) => {
                            editor.error = error;
                            editor.preview = Value::Null;
                        }
                    }
                    cx.notify();
                }
            });
        })
        .detach();
        cx.notify();
    }

    fn save_editor(&mut self, window: &Window, cx: &mut Context<Self>) {
        let Some(editor) = self.editor.as_mut() else {
            return;
        };
        if editor.saving || editor.confirming {
            return;
        }
        editor.saving = true;
        editor.revision += 1;
        let data = editor.data(&self.report_date, cx);
        self.call(
            "ui.market.preview",
            json!({"date": self.report_date, "data": data}),
            window,
            cx,
            |view, result, _, _| match result {
                Ok(preview) => {
                    view.manual = preview["data"].clone();
                    view.editor = None;
                }
                Err(error) => {
                    if let Some(editor) = view.editor.as_mut() {
                        editor.error = error;
                        editor.saving = false;
                    }
                }
            },
        );
        cx.notify();
    }

    fn confirm_editor(&mut self, clear: bool, window: &mut Window, cx: &mut Context<Self>) {
        let Some(editor) = self.editor.as_mut() else {
            return;
        };
        if editor.saving || editor.confirming {
            return;
        }
        editor.confirming = true;
        let message = if clear {
            "清空当前页签中填写的所有数值？"
        } else {
            "两个页签中的修改尚未保存，确认关闭？"
        };
        let confirm = window.prompt(
            PromptLevel::Warning,
            "确认放弃录入",
            Some(message),
            &["继续编辑", "放弃"],
            cx,
        );
        cx.spawn_in(window, async move |view, cx| {
            let answer = confirm.await;
            let _ = view.update_in(cx, |view, window, cx| {
                if let Some(editor) = view.editor.as_mut() {
                    editor.confirming = false;
                }
                if answer == Ok(1) {
                    if clear {
                        if let Some(editor) = view.editor.as_mut() {
                            editor.replace_period(&Value::Null, window, cx);
                            editor.paste = None;
                            editor.status.clear();
                            view.preview_market(true, window, cx);
                        }
                    } else {
                        view.editor = None;
                    }
                }
                cx.notify();
            });
        })
        .detach();
    }

    pub fn close_editor(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(editor) = self.editor.as_ref() else {
            return;
        };
        if editor.saving || editor.confirming {
            return;
        }
        if editor.initial == editor.data(&self.report_date, cx) {
            self.editor = None;
            cx.notify();
        } else {
            self.confirm_editor(false, window, cx);
        }
    }

    fn undo_paste(&mut self, window: &mut Window, cx: &mut Context<Self>) -> bool {
        let Some(editor) = self.editor.as_mut() else {
            return false;
        };
        let Some((before, _)) = editor.paste.take() else {
            return false;
        };
        editor.replace_period(&before, window, cx);
        editor.status = "已撤销粘贴".into();
        self.preview_market(true, window, cx);
        true
    }

    pub fn market_key(
        &mut self,
        event: &KeystrokeEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> bool {
        let key = &event.keystroke;
        let ctrl = key.modifiers.control || key.modifiers.platform;
        if key.key == "escape" {
            self.close_editor(window, cx);
            return true;
        }
        if ctrl && key.key == "enter" {
            self.save_editor(window, cx);
            return true;
        }
        let Some(editor) = self.editor.as_mut() else {
            return false;
        };
        if editor.saving || editor.confirming {
            return false;
        }
        let Some((row, col)) = editor.focused(window, cx) else {
            return false;
        };
        if ctrl && !key.modifiers.shift && key.key == "z" {
            return self.undo_paste(window, cx);
        }
        if ctrl && key.key == "v" {
            let Some(matrix) = cx
                .read_from_clipboard()
                .and_then(|clip| clip.text())
                .and_then(|text| paste_matrix(&text))
            else {
                return false;
            };
            let before = editor.data(&self.report_date, cx);
            let mut filled = 0;
            let mut dropped = 0;
            for (r, values) in matrix.iter().enumerate() {
                if r + row < editor.fields.len() {
                    filled += 1;
                }
                for (c, value) in values.iter().enumerate() {
                    if r + row < editor.fields.len() && c + col < COLUMNS.len() {
                        editor.set(r + row, c + col, value, window, cx);
                    } else if !value.is_empty() {
                        dropped += 1;
                    }
                }
            }
            editor.paste = Some((before, editor.data(&self.report_date, cx)));
            editor.status = format!("已从剪贴板填充 {filled} 行数据");
            if dropped > 0 {
                editor
                    .status
                    .push_str(&format!("，超出表格的 {dropped} 个单元格已忽略"));
            }
            editor.status.push_str("（Ctrl+Z 撤销）");
            self.preview_market(true, window, cx);
            return true;
        }
        if ctrl || key.modifiers.alt {
            return false;
        }
        if editor.fields.is_empty() {
            return false;
        }
        let last_row = editor.fields.len().saturating_sub(1);
        let next = match key.key.as_str() {
            "down" => (row + 1).min(last_row),
            "up" => row.saturating_sub(1),
            "enter" if key.modifiers.shift => row.saturating_sub(1),
            "enter" => (row + 1).min(last_row),
            _ => return false,
        };
        editor.cells[editor.period][next][col]
            .read(cx)
            .focus_handle(cx)
            .focus(window, cx);
        editor.scroll.scroll_to_item(next);
        cx.notify();
        true
    }

    pub fn render_editor(
        &self,
        p: Palette,
        window: &Window,
        cx: &Context<Self>,
    ) -> impl IntoElement {
        let editor = self.editor.as_ref().unwrap();
        let period = editor.period;
        let period_key = PERIODS[period].0;
        let saving = editor.saving;
        let mut tabs = line().h(px(36.)).bg(rgb(p.subtle));
        for (index, (_, label)) in PERIODS.iter().enumerate() {
            let count = editor.cells[index]
                .iter()
                .filter(|pair| {
                    pair.iter()
                        .all(|input| !input.read(cx).value().trim().is_empty())
                })
                .count();
            tabs = tabs.child(
                button(
                    ("market-tab", index),
                    format!("{label}  {count}/{}", editor.fields.len()),
                    p,
                    false,
                    saving,
                )
                .h_full()
                .w(px(125.))
                .rounded_none()
                .border_0()
                .border_t_2()
                .border_color(rgb(if index == period { p.accent } else { p.subtle }))
                .text_color(rgb(if index == period { p.accent } else { p.muted }))
                .bg(rgb(if index == period { p.surface } else { p.subtle }))
                .on_click(cx.listener(move |view, _, window, cx| {
                    let Some(editor) = view.editor.as_mut() else {
                        return;
                    };
                    editor.period = index;
                    editor.paste = None;
                    editor.status.clear();
                    editor.scroll.set_offset(point(px(0.), px(0.)));
                    view.preview_market(true, window, cx);
                })),
            );
        }
        let context = if period == 0 {
            format!(
                "当前：{} 日前　 对比：{} 日前",
                self.report_date,
                shift_date(&self.report_date, -1)
            )
        } else {
            let day = shift_date(&self.report_date, -2);
            format!("当前：{day} 实时　 对比：{day} 日前")
        };
        let mut table = column()
            .id("market-scroll")
            .track_scroll(&editor.scroll)
            .overflow_y_scroll()
            .min_h_0();
        for (row, field) in editor.fields.iter().enumerate() {
            let value = &editor.preview["deltas"][period_key][text(&field["key"])];
            let delta = match value.as_f64() {
                Some(delta) if delta > 0. => format!("+{delta}"),
                Some(delta) => delta.to_string(),
                None => "—".into(),
            };
            let focused = editor
                .focused(window, cx)
                .is_some_and(|(index, _)| row == index);
            let mut item = line()
                .px_2()
                .h(px(43.))
                .flex_shrink_0()
                .border_b_1()
                .border_color(rgb(p.subtle))
                .when(focused, |item| item.bg(rgb(p.selection)))
                .child(div().flex_1().child(format!(
                    "{}（{}）",
                    text(&field["name"]),
                    text(&field["unit"])
                )));
            for (col, kind) in ["当前值", "对比值"].iter().enumerate() {
                item = item.child(
                    line().w(px(183.)).justify_end().child(
                        div()
                            .w(px(110.))
                            .h(px(32.))
                            .rounded(px(8.))
                            .bg(rgb(p.subtle))
                            .border_1()
                            .border_color(rgb(
                                if focused && editor.focused(window, cx) == Some((row, col)) {
                                    p.accent
                                } else {
                                    p.border
                                },
                            ))
                            .child(
                                Input::new(&editor.cells[period][row][col])
                                    .appearance(false)
                                    .disabled(saving)
                                    .aria_label(format!("{}{kind}", text(&field["name"]))),
                            ),
                    ),
                );
            }
            table = table.child(
                item.child(
                    div()
                        .w(px(136.))
                        .pr(px(6.))
                        .text_right()
                        .text_color(rgb(match value.as_f64() {
                            Some(v) if v > 0. => p.danger,
                            Some(v) if v < 0. => p.success,
                            _ => p.muted,
                        }))
                        .child(delta),
                ),
            );
        }
        let header = line()
            .px_2()
            .h(px(30.))
            .flex_shrink_0()
            .bg(rgb(p.subtle))
            .child(div().flex_1().child("指标"))
            .child(div().w(px(183.)).text_right().child("当前值"))
            .child(div().w(px(183.)).text_right().child("对比值"))
            .child(div().w(px(136.)).text_right().child("增减（自动）"));
        let has_values = editor.cells[period]
            .iter()
            .flatten()
            .any(|cell| !cell.read(cx).value().trim().is_empty());
        overlay(p).child(
            column()
                .w(px(860.).min(window.viewport_size().width * 0.95))
                .max_h(px(700.).min(window.viewport_size().height * 0.94))
                .px(px(18.))
                .bg(rgb(p.surface))
                .rounded(px(11.))
                .shadow_lg()
                .child(
                    line()
                        .h(px(56.))
                        .flex_shrink_0()
                        .border_b_1()
                        .border_color(rgb(p.border))
                        .justify_between()
                        .child(
                            div()
                                .text_size(px(16.))
                                .font_weight(FontWeight::SEMIBOLD)
                                .child("手动填写数据"),
                        )
                        .child(
                            button("market-close", "×", p, false, saving)
                                .w(px(37.))
                                .px_0()
                                .on_click(
                                    cx.listener(|view, _, window, cx| {
                                        view.close_editor(window, cx)
                                    }),
                                ),
                        ),
                )
                .child(
                    line()
                        .mt(px(15.))
                        .flex_shrink_0()
                        .justify_between()
                        .child(tabs)
                        .child(
                            div()
                                .px_2()
                                .rounded(px(6.))
                                .bg(rgb(p.selection))
                                .text_size(px(11.))
                                .text_color(rgb(p.accent))
                                .child(context),
                        ),
                )
                .child(
                    line()
                        .h(px(66.))
                        .flex_shrink_0()
                        .text_color(rgb(p.muted))
                        .child("可从 Excel 或 WPS 复制当前值、对比值，粘贴到表格中的任意输入格。"),
                )
                .child(header)
                .child(table)
                .when(!editor.error.is_empty(), |panel| {
                    panel.child(div().text_color(rgb(p.danger)).child(editor.error.clone()))
                })
                .child(
                    line()
                        .h(px(53.))
                        .mt(px(19.))
                        .border_t_1()
                        .border_color(rgb(p.border))
                        .gap_2()
                        .flex_shrink_0()
                        .child(
                            button("market-clear", "清空本页", p, false, saving || !has_values)
                                .on_click(cx.listener(|view, _, window, cx| {
                                    view.confirm_editor(true, window, cx)
                                })),
                        )
                        .child(div().text_color(rgb(p.muted)).child(editor.status.clone()))
                        .when(editor.paste.is_some(), |bar| {
                            bar.child(
                                button("market-undo", "撤销粘贴", p, false, saving).on_click(
                                    cx.listener(|view, _, window, cx| {
                                        view.undo_paste(window, cx);
                                    }),
                                ),
                            )
                        })
                        .child(div().flex_1())
                        .child(button("market-cancel", "取消", p, false, saving).on_click(
                            cx.listener(|view, _, window, cx| view.close_editor(window, cx)),
                        ))
                        .child(
                            button(
                                "market-save",
                                if saving {
                                    "正在校验…"
                                } else {
                                    "保存并返回  Ctrl+↩"
                                },
                                p,
                                true,
                                saving,
                            )
                            .on_click(
                                cx.listener(|view, _, window, cx| view.save_editor(window, cx)),
                            ),
                        ),
                ),
        )
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn paste_matches_excel_line_endings_and_localized_numbers() {
        let matrix = super::paste_matrix(" １２，３４５ \t−６\r\n/\t—\r").unwrap();
        assert_eq!(matrix, [["12345", "-6"], ["", ""]]);
        assert!(super::paste_matrix("12").is_none());
    }
}
