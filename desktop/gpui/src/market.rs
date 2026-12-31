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
    fetching: bool,
    fetch_generation: u64,
    fetch_progress: String,
    fetch_warnings: Vec<String>,
    fetched_once: bool,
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
                                if matches!(event, InputEvent::Change)
                                    && view.editor.as_ref().is_some_and(|e| !e.fetching)
                                {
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
            fetching: false,
            fetch_generation: 0,
            fetch_progress: String::new(),
            fetch_warnings: Vec::new(),
            fetched_once: false,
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
                let value = cell_text(&before[PERIODS[self.period].0][text(&field["key"])][kind]);
                self.set(row, col, &value, window, cx);
            }
        }
    }

    fn apply_fetched_data(
        &mut self,
        data: &Value,
        date: &str,
        window: &mut Window,
        cx: &mut Context<Pilot>,
    ) {
        for (period_idx, (period_key, _)) in PERIODS.iter().enumerate() {
            for (row, field) in self.fields.iter().enumerate() {
                let key = text(&field["key"]);
                for (col, col_key) in COLUMNS.iter().enumerate() {
                    let text_val = cell_text(&data[period_key][key][col_key]);
                    self.cells[period_idx][row][col]
                        .update(cx, |cell, cx| cell.set_value(text_val, window, cx));
                }
            }
        }
        self.paste = None;
        self.status.clear();
        self.initial = self.data(date, cx);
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

fn clean_f64(value: f64) -> f64 {
    let rounded = (value * 1e9).round() / 1e9;
    if rounded == 0.0 {
        0.0
    } else {
        rounded
    }
}

fn format_delta(value: f64) -> String {
    let cleaned = clean_f64(value);
    if cleaned > 0.0 {
        format!("+{cleaned}")
    } else {
        cleaned.to_string()
    }
}

fn cell_text(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(value) => value.clone(),
        Value::Number(num) => {
            if let Some(i) = num.as_i64() {
                i.to_string()
            } else if let Some(u) = num.as_u64() {
                u.to_string()
            } else if let Some(f) = num.as_f64() {
                clean_f64(f).to_string()
            } else {
                num.to_string()
            }
        }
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
                        let has_saved = view.market_preview_ready
                            && !view.manual.is_null()
                            && view.manual["report_date"] == view.report_date;
                        let initial = if has_saved {
                            view.manual.clone()
                        } else {
                            Value::Null
                        };
                        let mut editor = MarketEditor::new(
                            rows(&fields).to_vec(),
                            initial,
                            &view.report_date,
                            window,
                            cx,
                        );
                        editor.fetched_once = has_saved;
                        view.editor = Some(editor);
                        view.error.clear();
                        if has_saved {
                            view.preview_market(true, window, cx);
                        } else {
                            view.start_market_fetch(window, cx);
                        }
                    }
                    Err(error) => view.error = error,
                }
            },
        );
    }

    fn start_market_fetch(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(editor) = self.editor.as_mut() else {
            return;
        };
        if editor.fetching || editor.saving || editor.confirming {
            return;
        }
        editor.fetching = true;
        editor.fetch_generation = editor.fetch_generation.wrapping_add(1);
        let local_gen = editor.fetch_generation;
        editor.fetch_progress = "正在准备抓取清能网站与本地收益表数据…".into();
        editor.fetch_warnings.clear();
        editor.error.clear();
        editor.status.clear();
        editor.paste = None;
        let params = json!({
            "date": self.report_date,
            "day_report": text(&self.report["day_report"]),
            "previous_report": text(&self.report["previous_report"]),
            "d2_report": text(&self.report["d2_report"]),
        });
        self.call(
            "ui.market.fetch.start",
            params,
            window,
            cx,
            move |view, result, window, cx| {
                let matches = view
                    .editor
                    .as_ref()
                    .is_some_and(|e| e.fetching && e.fetch_generation == local_gen);
                if !matches {
                    return;
                }
                match result {
                    Ok(status) => {
                        let backend_gen = status["generation"].as_u64().unwrap_or(0);
                        if let Some(editor) = view.editor.as_mut() {
                            let message = text(&status["message"]);
                            if !message.is_empty() {
                                editor.fetch_progress = message.to_owned();
                            }
                        }
                        if status["running"] == true {
                            view.poll_market_fetch(local_gen, backend_gen, window, cx);
                        } else {
                            view.finish_market_fetch(local_gen, status, window, cx);
                        }
                    }
                    Err(error) => {
                        if let Some(editor) = view.editor.as_mut() {
                            editor.fetching = false;
                            editor.fetch_progress.clear();
                            editor.error = error;
                        }
                    }
                }
            },
        );
        cx.notify();
    }

    fn poll_market_fetch(
        &mut self,
        local_gen: u64,
        backend_gen: u64,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let service = self.backend.clone();
        cx.spawn_in(window, async move |view, cx| {
            loop {
                cx.background_executor()
                    .timer(std::time::Duration::from_millis(300))
                    .await;
                let keep_going = view
                    .update_in(cx, |view, _, _| {
                        view.editor
                            .as_ref()
                            .is_some_and(|e| e.fetching && e.fetch_generation == local_gen)
                    })
                    .unwrap_or(false);
                if !keep_going {
                    break;
                }
                let svc = service.clone();
                let result = cx
                    .background_spawn(async move {
                        svc.request("ui.market.fetch.status", json!({}))
                    })
                    .await;
                let should_continue = view
                    .update_in(cx, |view, window, cx| {
                        let active = view
                            .editor
                            .as_ref()
                            .is_some_and(|e| e.fetching && e.fetch_generation == local_gen);
                        if !active {
                            return false;
                        }
                        match result {
                            Ok(status) => {
                                if backend_gen != 0
                                    && status["generation"]
                                        .as_u64()
                                        .is_some_and(|g| g != backend_gen)
                                {
                                    return false;
                                }
                                if status["running"] == true {
                                    if let Some(editor) = view.editor.as_mut() {
                                        let message = text(&status["message"]);
                                        if !message.is_empty() {
                                            editor.fetch_progress = message.to_owned();
                                        }
                                    }
                                    cx.notify();
                                    true
                                } else {
                                    view.finish_market_fetch(local_gen, status, window, cx);
                                    false
                                }
                            }
                            Err(error) => {
                                if let Some(editor) = view.editor.as_mut() {
                                    editor.fetching = false;
                                    editor.fetch_progress.clear();
                                    editor.error = error;
                                }
                                cx.notify();
                                false
                            }
                        }
                    })
                    .unwrap_or(false);
                if !should_continue {
                    break;
                }
            }
        })
        .detach();
    }

    fn finish_market_fetch(
        &mut self,
        local_gen: u64,
        status: Value,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let report_date = self.report_date.clone();
        let Some(editor) = self.editor.as_mut().filter(|e| e.fetch_generation == local_gen) else {
            return;
        };
        if status["cancelled"] == true {
            editor.fetching = false;
            editor.fetch_progress.clear();
            cx.notify();
            return;
        }
        if status["data"].is_object() {
            editor.apply_fetched_data(&status["data"], &report_date, window, cx);
        }
        editor.fetching = false;
        editor.fetched_once = true;
        editor.fetch_progress.clear();
        editor.fetch_warnings = rows(&status["warnings"])
            .iter()
            .filter_map(|item| item.as_str().map(str::to_owned))
            .collect();
        editor.error = text(&status["error"]).to_owned();
        self.preview_market(true, window, cx);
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
        if editor.fetching || editor.saving || editor.confirming {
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
                    view.market_preview_ready = true;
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
        if editor.fetching || editor.saving || editor.confirming {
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
        if editor.fetching {
            let service = self.backend.clone();
            cx.background_spawn(async move {
                let _ = service.request("ui.market.fetch.cancel", json!({}));
            })
            .detach();
            self.editor = None;
            cx.notify();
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
        if editor.fetching || editor.saving || editor.confirming {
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
        let fetching = editor.fetching;
        let busy = saving || fetching;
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
                    busy,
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
                    if editor.fetching || editor.saving {
                        return;
                    }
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
                Some(delta) => format_delta(delta),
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
                                    .disabled(busy)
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
                        .text_color(rgb(match value.as_f64().map(clean_f64) {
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
        let warning_lines: Vec<String> = editor
            .fetch_warnings
            .iter()
            .take(3)
            .cloned()
            .collect();
        let extra_warnings = editor.fetch_warnings.len().saturating_sub(warning_lines.len());
        overlay(p).child(
            column()
                .w(px(860.).min(window.viewport_size().width * 0.95))
                .max_h(px(740.).min(window.viewport_size().height * 0.94))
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
                                .child("数据预览"),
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
                .when(fetching, |panel| {
                    panel.child(
                        line()
                            .my(px(10.))
                            .px(px(12.))
                            .py(px(10.))
                            .gap_2()
                            .flex_shrink_0()
                            .rounded(px(8.))
                            .bg(rgb(p.selection))
                            .text_color(rgb(p.accent))
                            .child(div().size(px(7.)).rounded_full().bg(rgb(p.accent)))
                            .child(div().flex_1().truncate().child(
                                if editor.fetch_progress.is_empty() {
                                    "正在抓取清能网站与本地收益表数据…".to_owned()
                                } else {
                                    editor.fetch_progress.clone()
                                },
                            ))
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(rgb(p.muted))
                                    .child("可点取消或按 Esc 中断"),
                            ),
                    )
                })
                .when(!fetching, |panel| {
                    panel.child(
                        line()
                            .py(px(10.))
                            .flex_shrink_0()
                            .text_color(rgb(p.muted))
                            .child("自动抓取网站指标与收益表均价；支持直接修改或从 Excel/WPS 复制粘贴（Ctrl+V / Ctrl+Z），保存后生成日报优先采用确认值。"),
                    )
                })
                .when(!fetching && !warning_lines.is_empty(), |panel| {
                    let mut box_col = column()
                        .mb(px(8.))
                        .px(px(10.))
                        .py(px(8.))
                        .gap_1()
                        .flex_shrink_0()
                        .rounded(px(8.))
                        .bg(rgb(p.subtle))
                        .border_1()
                        .border_color(rgb(p.border))
                        .text_size(px(12.))
                        .text_color(rgb(p.warning));
                    for item in warning_lines {
                        box_col = box_col.child(div().child(format!("• {item}")));
                    }
                    if extra_warnings > 0 {
                        box_col = box_col.child(
                            div()
                                .text_color(rgb(p.muted))
                                .child(format!("另有 {extra_warnings} 条提示，请核对上方空白或异常项。")),
                        );
                    }
                    panel.child(box_col)
                })
                .child(header)
                .child(table)
                .when(!editor.error.is_empty(), |panel| {
                    panel.child(
                        div()
                            .pt_1()
                            .text_color(rgb(p.danger))
                            .child(editor.error.clone()),
                    )
                })
                .child(
                    line()
                        .h(px(53.))
                        .mt(px(14.))
                        .border_t_1()
                        .border_color(rgb(p.border))
                        .gap_2()
                        .flex_shrink_0()
                        .child(
                            button(
                                "market-refetch",
                                if fetching { "抓取中…" } else { "重新抓取" },
                                p,
                                false,
                                busy || editor.confirming,
                            )
                            .on_click(cx.listener(|view, _, window, cx| {
                                view.start_market_fetch(window, cx)
                            })),
                        )
                        .child(
                            button("market-clear", "清空本页", p, false, busy || !has_values)
                                .on_click(cx.listener(|view, _, window, cx| {
                                    view.confirm_editor(true, window, cx)
                                })),
                        )
                        .child(div().text_color(rgb(p.muted)).child(editor.status.clone()))
                        .when(editor.paste.is_some(), |bar| {
                            bar.child(
                                button("market-undo", "撤销粘贴", p, false, busy).on_click(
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
                                if fetching {
                                    "正在抓取…"
                                } else if saving {
                                    "正在校验…"
                                } else {
                                    "保存并返回  Ctrl+↩"
                                },
                                p,
                                true,
                                busy,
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
    use serde_json::json;

    #[test]
    fn paste_matches_excel_line_endings_and_localized_numbers() {
        let matrix = super::paste_matrix(" １２，３４５ \t−６\r\n/\t—\r").unwrap();
        assert_eq!(matrix, [["12345", "-6"], ["", ""]]);
        assert!(super::paste_matrix("12").is_none());
    }

    #[test]
    fn delta_and_cell_text_strip_float_subtraction_noise() {
        assert_eq!(super::format_delta(34.399999999999864), "+34.4");
        assert_eq!(super::format_delta(-0.0), "0");
        assert_eq!(super::format_delta(-12.25), "-12.25");
        assert_eq!(super::cell_text(&json!(1234.5600000000002)), "1234.56");
        assert_eq!(super::cell_text(&json!(105)), "105");
    }
}
