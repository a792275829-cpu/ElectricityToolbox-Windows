//! All 16 tool forms synced 1:1 with macOS `gpui-pilot/src/forms.rs`.
use super::*;
use crate::theme::{button, column, icon, line, quiet, shift_date, Palette};
use gpui_kit::component::input::Input;

#[derive(Default)]
pub struct ToolForms {
    pub(crate) values: HashMap<String, Value>,
    inputs: HashMap<(String, String), Entity<InputState>>,
}

impl ToolForms {
    pub fn load(boot: &Value, window: &mut Window, cx: &mut Context<Pilot>) -> Self {
        let mut forms = Self::default();
        for tool in rows(&boot["catalog"]) {
            let id = text(&tool["id"]);
            let mut values = boot["initial"][id].clone();
            if !values.is_object() {
                values = json!({});
            }
            for field in rows(&tool["fields"]) {
                let key = text(&field["key"]);
                if values[key].is_null() {
                    values[key] = field["default"].clone();
                }
                if matches!(
                    text(&field["kind"]),
                    "date" | "number" | "text" | "directory"
                ) {
                    let value = match &values[key] {
                        Value::String(value) => value.clone(),
                        value => value.to_string(),
                    };
                    let input = cx.new(|cx| InputState::new(window, cx));
                    input.update(cx, |input, cx| input.set_value(value, window, cx));
                    if field["kind"] == "date" && id != ONLINE {
                        Pilot::bind_date(&input, window, cx).detach();
                    }
                    forms.inputs.insert((id.into(), key.into()), input);
                }
            }
            forms.values.insert(id.into(), values);
        }
        forms
    }

    fn input(&self, tool: &str, key: &str) -> Option<&Entity<InputState>> {
        self.inputs.get(&(tool.to_owned(), key.to_owned()))
    }

    pub fn date_groups(&self, tool: &str) -> Vec<Vec<Entity<InputState>>> {
        let keys: &[&[&str]] = match tool {
            "market-table" | "spot-price" | "transaction-info" | "power-benefit" => {
                &[&["start_date", "end_date"]]
            }
            "report" => &[&["report_date"]],
            "wind-forecast" | "guangdong-price" => &[&["run_date"]],
            _ => &[],
        };
        keys.iter()
            .map(|keys| {
                keys.iter()
                    .filter_map(|key| self.input(tool, key).cloned())
                    .collect()
            })
            .collect()
    }

    pub fn value(&self, tool: &str, key: &str, cx: &App) -> Value {
        if let Some(input) = self.input(tool, key) {
            return json!(input.read(cx).value().as_ref());
        }
        self.values
            .get(tool)
            .map_or(Value::Null, |values| values[key].clone())
    }

    pub(crate) fn set(
        &mut self,
        tool: &str,
        key: &str,
        value: Value,
        window: &mut Window,
        cx: &mut Context<Pilot>,
    ) {
        if let Some(input) = self.input(tool, key) {
            input.update(cx, |input, cx| input.set_value(text(&value), window, cx));
        }
        if let Some(values) = self.values.get_mut(tool) {
            values[key] = value;
        }
        cx.notify();
    }
}

fn basename(path: &str) -> String {
    PathBuf::from(path)
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_else(|| path.to_owned())
}

fn path_detail(path: &str) -> String {
    let sep = if path.contains('\\') { '\\' } else { '/' };
    let parts: Vec<_> = path
        .split(['/', '\\'])
        .filter(|part| !part.is_empty())
        .collect();
    let end = parts.len().saturating_sub(1);
    parts[end.saturating_sub(2)..end].join(&sep.to_string())
}

fn badge(label: impl Into<SharedString>, p: Palette) -> Div {
    div()
        .rounded(px(6.))
        .px(px(7.))
        .py(px(2.))
        .text_size(px(11.))
        .line_height(px(16.))
        .font_weight(FontWeight::SEMIBOLD)
        .text_color(rgb(p.muted))
        .bg(rgb(p.subtle))
        .child(label.into())
}

fn heading(label: impl Into<SharedString>, p: Palette) -> Div {
    div()
        .text_size(px(12.))
        .text_color(rgb(p.muted))
        .font_weight(FontWeight::SEMIBOLD)
        .child(label.into())
}

impl Pilot {
    pub(crate) fn tool(&self) -> &Value {
        rows(&self.boot["catalog"])
            .iter()
            .find(|item| item["id"] == self.current)
            .unwrap_or(&Value::Null)
    }

    pub(crate) fn values(&self, cx: &App) -> Value {
        if self.current == ONLINE {
            return json!({
                "start_date": self.dates[0].read(cx).value().as_ref(),
                "end_date": self.dates[1].read(cx).value().as_ref(),
            });
        }
        if self.current == REPORT {
            let mut values = self.report.clone();
            values["report_date"] = json!(self.report_date);
            if !self.report_date.is_empty() && !self.manual.is_null() {
                values["manual_market"] = json!(self.manual.to_string());
            }
            return values;
        }
        if self.current == "wps-writer" {
            return self.wps_values();
        }
        Value::Object(
            rows(&self.tool()["fields"])
                .iter()
                .map(|field| {
                    let key = text(&field["key"]);
                    (key.to_owned(), self.forms.value(&self.current, key, cx))
                })
                .collect(),
        )
    }

    pub(crate) fn summary_preview(&self, values: &Value) -> Option<&Value> {
        let task = rows(&self.tasks).iter().rev().find(|task| {
            task["tool_id"] == "summary-upload" && task["action"] == "preview"
        })?;
        let result = &task["result"];
        let preview = &result["upload_preview"];
        (task["state"] == "succeeded"
            && preview["source"] == values["input_dir"]
            && preview["mode"] == values["mode"])
            .then_some(result)
    }

    pub(crate) fn main_action(&self) -> &str {
        if self.current == "guangdong-price" {
            if self.forecast_predict {
                "predict"
            } else {
                "update"
            }
        } else {
            "run"
        }
    }

    pub(crate) fn tool_form(&self, narrow: bool, p: Palette, cx: &Context<Self>) -> Div {
        let tool = self.current.as_str();
        let disabled = self.busy() || self.backend.is_disconnected();
        let mut form = column().gap(px(10.));
        match tool {
            "spot-price" | "power-benefit" => {
                let selected = ["guihu", "tuolian", "haifeng"]
                    .into_iter()
                    .filter(|key| self.forms.value(tool, &format!("{key}_selected"), cx) == true)
                    .count();
                form = form
                    .child(self.tool_dates(
                        if tool == "spot-price" {
                            "更新日期"
                        } else {
                            "日期范围"
                        },
                        "start_date",
                        tool == "power-benefit",
                        narrow,
                        p,
                        cx,
                    ))
                    .child(
                        div()
                            .h(px(18.))
                            .border_b_1()
                            .border_color(rgb(p.border_subtle)),
                    )
                    .child(
                        line()
                            .justify_between()
                            .child(heading(format!("场站工作簿（已选 {selected} / 3）"), p))
                            .child(
                                div()
                                    .text_size(px(12.))
                                    .text_color(rgb(p.muted))
                                    .child("支持直接拖入 .xlsx"),
                            ),
                    );
                for (key, name) in [("guihu", "归湖"), ("tuolian", "鮀莲"), ("haifeng", "海风")]
                {
                    let selected_key = format!("{key}_selected");
                    let workbook = format!("{key}_workbook");
                    let enabled = self.forms.value(tool, &selected_key, cx) == true;
                    let remembered = self.forms.value(tool, &workbook, cx);
                    let hint = if text(&remembered).is_empty() {
                        "勾选后展开工作簿设置".to_owned()
                    } else {
                        format!("已记忆 {} · 勾选以启用", basename(text(&remembered)))
                    };
                    form = form.child(
                        column()
                            .py(px(6.))
                            .gap_1()
                            .when(key != "haifeng", |row| {
                                row.border_b_1().border_color(rgb(p.border_subtle))
                            })
                            .child(
                                line()
                                    .gap(px(10.))
                                    .min_h(px(32.))
                                    .child(div().w(px(64.)).flex_shrink_0().child(
                                        self.check_field(&selected_key, name, disabled, p, cx),
                                    ))
                                    .when(enabled, |row| {
                                        row.child(self.form_field(&workbook, "", narrow, p, cx))
                                    })
                                    .when(!enabled, |row| {
                                        row.child(
                                            div().truncate().text_color(rgb(p.muted)).child(hint),
                                        )
                                    }),
                            )
                            .when(
                                tool == "power-benefit" && key == "haifeng" && enabled,
                                |row| {
                                    row.child(
                                        div().text_color(rgb(p.danger)).child(
                                            if text(&self.forms.value(tool, "start_date", cx))
                                                .is_empty()
                                            {
                                                "海风已选，请填写开始日期。"
                                            } else {
                                                "海风将覆盖所选日期内目标列的值及公式。"
                                            },
                                        ),
                                    )
                                },
                            ),
                    );
                }
            }
            "market-table" => {
                form = form
                    .child(self.tool_dates("日前日期", "start_date", false, narrow, p, cx))
                    .child(self.form_field("workbook", "市场 Excel", narrow, p, cx))
            }
            "transaction-info" => {
                form = form
                    .child(self.form_field("workbook", "目标工作簿", narrow, p, cx))
                    .child(self.tool_dates("日前日期", "start_date", true, narrow, p, cx))
            }
            "wind-forecast" => {
                form = form.child(self.tool_dates("运行日期", "run_date", false, narrow, p, cx))
            }
            "guangdong-price" => {
                form = form
                    .child(heading("共享上下文", p))
                    .child(self.tool_dates("运行日 D", "run_date", false, narrow, p, cx))
                    .child(self.form_field("master_workbook", "数据总表", narrow, p, cx))
                    .when(self.forecast_predict, |form| {
                        form.child(
                            div()
                                .h(px(18.))
                                .border_b_1()
                                .border_color(rgb(p.border_subtle)),
                        )
                        .child(heading("预测输出", p))
                        .child(self.form_field(
                            "prediction_output_dir",
                            "输出目录",
                            narrow,
                            p,
                            cx,
                        ))
                    });
            }
            "summary-upload" | "daily-pdf-parser" => {
                form = form.child(self.form_field("mode", "执行功能", narrow, p, cx));
                if tool == "summary-upload" {
                    form = form.child(self.form_field("input_dir", "复盘文件夹", narrow, p, cx));
                } else {
                    let save = self.forms.value(tool, "mode", cx) != "upload";
                    form = form
                        .child(self.form_field("pdf_path", "运行日报 PDF", narrow, p, cx))
                        .child(self.form_field(
                            "output_path",
                            if save {
                                "输出 Excel"
                            } else {
                                "报价容量 Excel"
                            },
                            narrow,
                            p,
                            cx,
                        ));
                }
            }
            "trade-analysis" | "section-analysis" => {
                form = form
                    .child(heading(
                        if tool == "trade-analysis" {
                            "待分析文件"
                        } else {
                            "节点电价文件"
                        },
                        p,
                    ))
                    .child(self.form_field("files", "", narrow, p, cx))
                    .when(tool == "trade-analysis", |form| {
                        form.child(
                            div()
                                .h(px(18.))
                                .border_b_1()
                                .border_color(rgb(p.border_subtle)),
                        )
                        .child(self.form_field(
                            "output_dir",
                            "输出目录",
                            narrow,
                            p,
                            cx,
                        ))
                    });
            }
            "report" => {
                form = form
                    .child(
                        line()
                            .justify_between()
                            .child(heading("报告日期与来源", p))
                            .child(self.match_button("按日期自动匹配 Excel", disabled, p, cx)),
                    )
                    .child(self.tool_dates("报告日期", "report_date", false, narrow, p, cx));
                for (key, label) in [
                    ("online_workbook", "前一日（上网电量）"),
                    ("day_ahead_workbook", "报告日（日前电量/价格）"),
                    ("daily_workbook", "前两日（日清数据）"),
                    ("template_report", "Word 模板（可选）"),
                ] {
                    form = form.child(self.form_field(key, label, narrow, p, cx));
                }
                form = form
                    .child(
                        div()
                            .h(px(18.))
                            .border_b_1()
                            .border_color(rgb(p.border_subtle)),
                    )
                    .child(
                        line()
                            .gap_3()
                            .flex_wrap()
                            .child(self.check_field(
                                "fetch_data",
                                "抓取网站数据并汇总 Excel",
                                disabled,
                                p,
                                cx,
                            ))
                            .child(self.check_field(
                                "generate_word",
                                "生成 Word 报告",
                                disabled,
                                p,
                                cx,
                            )),
                    );
            }
            "group-upload" | "private-batch-upload" => {
                if tool == "private-batch-upload" {
                    let summary = self.forms.value(tool, "summary_type", cx);
                    form = form
                        .child(self.form_field("unit", "上传单元", narrow, p, cx))
                        .child(Self::label_row(
                            "账单类型",
                            narrow,
                            p,
                            line()
                                .gap_2()
                                .child(
                                    quiet(
                                        "monthly-statement",
                                        if summary == "none" {
                                            "☐ 月度结算单"
                                        } else {
                                            "☑ 月度结算单"
                                        },
                                        p,
                                        disabled,
                                    )
                                    .on_click(cx.listener(
                                        |view, _, window, cx| {
                                            let tool = "private-batch-upload";
                                            let next = if view.forms.value(tool, "summary_type", cx)
                                                == "none"
                                            {
                                                "formal"
                                            } else {
                                                "none"
                                            };
                                            view.forms.set(
                                                tool,
                                                "summary_type",
                                                json!(next),
                                                window,
                                                cx,
                                            );
                                        },
                                    )),
                                )
                                .when(summary != "none", |row| {
                                    row.child(self.form_field("summary_type", "", narrow, p, cx))
                                }),
                        ))
                        .child(
                            div()
                                .h(px(18.))
                                .border_b_1()
                                .border_color(rgb(p.border_subtle)),
                        );
                }
                form = form
                    .child(heading("待上传文件", p))
                    .child(self.form_field("files", "", narrow, p, cx));
            }
            _ => {}
        }
        self.form_extras(form, p, cx)
    }

    fn tool_dates(
        &self,
        label: &str,
        key: &str,
        optional: bool,
        narrow: bool,
        p: Palette,
        cx: &Context<Self>,
    ) -> Div {
        let field = self.forms.input(&self.current, key).cloned();
        let end = if key == "start_date" {
            self.forms.input(&self.current, "end_date").cloned()
        } else {
            None
        };
        let fields: Vec<_> = field.into_iter().chain(end).collect();
        let date_controls = self.dates_row(label, &fields, optional, p, cx);
        let date = self.forms.value(&self.current, key, cx);
        let count = self.forms.value(&self.current, "forecast_days", cx);
        let count = text(&count)
            .parse::<i64>()
            .ok()
            .filter(|days| (1..=15).contains(days));
        let predicted = count
            .filter(|_| self.current == "guangdong-price")
            .map(|days| {
                let start = shift_date(text(&date), 1);
                if start.is_empty() {
                    String::new()
                } else if days == 1 {
                    format!("预测 {start}")
                } else {
                    format!("预测 {start} 至 {}", shift_date(text(&date), days))
                }
            })
            .unwrap_or_default();
        self.labeled_field(
            label,
            narrow,
            p,
            line()
                .gap_2()
                .flex_wrap()
                .child(date_controls)
                .when(!predicted.is_empty(), |row| row.child(badge(predicted, p))),
        )
    }

    fn check_field(
        &self,
        key: &str,
        title: &str,
        disabled: bool,
        p: Palette,
        cx: &Context<Self>,
    ) -> Stateful<Div> {
        let owner = self.current.clone();
        let key = key.to_owned();
        let selected = self.forms.value(&owner, &key, cx) == true;
        quiet(
            SharedString::from(key.clone()),
            format!("{} {title}", if selected { "☑" } else { "☐" }),
            p,
            disabled,
        )
        .aria_label(title.to_owned())
        .role(Role::CheckBox)
        .aria_selected(selected)
        .justify_start()
        .h(px(28.))
        .px_1()
        .on_click(cx.listener(move |view, _, window, cx| {
            if !disabled && view.current == owner {
                view.forms.set(&owner, &key, json!(!selected), window, cx);
            }
        }))
    }

    fn match_button(
        &self,
        title: &str,
        disabled: bool,
        p: Palette,
        cx: &Context<Self>,
    ) -> Stateful<Div> {
        quiet("auto-match", title.to_owned(), p, disabled)
            .h(px(26.))
            .on_click(cx.listener(move |view, _, window, cx| {
                if !disabled {
                    view.auto_match(window, cx);
                }
            }))
    }

    pub(crate) fn form_field(
        &self,
        key: &str,
        label: &str,
        narrow: bool,
        p: Palette,
        cx: &Context<Self>,
    ) -> Div {
        let Some(field) = rows(&self.tool()["fields"])
            .iter()
            .find(|row| row["key"] == key)
        else {
            return div();
        };
        let owner = self.current.clone();
        let key = key.to_owned();
        let disabled = self.busy() || self.backend.is_disconnected();
        let value = self.forms.value(&owner, &key, cx);
        let kind = text(&field["kind"]);
        let slot_label = if label.is_empty() {
            text(&field["label"])
        } else {
            label
        };
        let body = match kind {
            "files" => return self.file_card(field, disabled, p, cx),
            "file" | "save" | "directory" => {
                let path = text(&value).to_owned();
                let empty = path.is_empty();
                let save = kind == "save" && self.forms.value(&owner, "mode", cx) != "upload";
                let title = if empty {
                    if save {
                        "点击选择保存位置".to_owned()
                    } else if kind == "directory" {
                        "点击选择目录".to_owned()
                    } else {
                        format!(
                            "点击选择或拖入 {}",
                            rows(&field["extensions"])
                                .iter()
                                .map(|ext| format!(".{}", text(ext)))
                                .collect::<Vec<_>>()
                                .join(" / ")
                        )
                    }
                } else {
                    basename(&path)
                };
                let parent = path_detail(&path);
                let date = match (owner.as_str(), key.as_str()) {
                    ("report", "online_workbook" | "day_ahead_workbook" | "daily_workbook") => {
                        let offset = match key.as_str() {
                            "online_workbook" => -1,
                            "daily_workbook" => -2,
                            _ => 0,
                        };
                        shift_date(text(&self.forms.value(&owner, "report_date", cx)), offset)
                    }
                    ("daily-pdf-parser", "pdf_path") => self
                        .forms
                        .value(&owner, "_date", cx)
                        .as_str()
                        .filter(|date| !date.is_empty())
                        .map(|date| format!("报告日 {date}"))
                        .unwrap_or_default(),
                    _ => String::new(),
                };
                let group = SharedString::from(format!("file-slot-{key}"));
                let choose = field.clone();
                let drop_field = field.clone();
                let clear = field.clone();
                let drop_owner = owner.clone();
                line()
                    .flex_1()
                    .min_w_0()
                    .h(px(36.))
                    .group(group.clone())
                    .border_1()
                    .border_color(rgb(p.border))
                    .rounded(px(8.))
                    .when(empty, |slot| slot.bg(rgb(p.subtle)).border_dashed())
                    .child(
                        line()
                            .id(SharedString::from(key.clone()))
                            .h_full()
                            .flex_1()
                            .min_w_0()
                            .gap_2()
                            .px(px(10.))
                            .aria_label(format!("{slot_label} · 选择路径"))
                            .text_color(rgb(if empty { p.muted } else { p.text }))
                            .child(
                                gpui_kit::component::Icon::new(if empty {
                                    gpui_kit::component::IconName::Plus
                                } else {
                                    gpui_kit::component::IconName::File
                                })
                                .size(px(14.))
                                .text_color(rgb(p.muted)),
                            )
                            .child(div().truncate().child(title))
                            .when(!disabled, |slot| {
                                slot.cursor_pointer()
                                    .role(Role::Button)
                                    .focusable()
                                    .tab_stop(true)
                                    .hover(|style| style.bg(rgb(p.hover)))
                                    .on_click(cx.listener(move |view, _, window, cx| {
                                        view.pick_field(choose.clone(), save, window, cx)
                                    }))
                                    .can_drop(|drop, _, _| drop.is::<ExternalPaths>())
                                    .on_drop(cx.listener(
                                        move |view, paths: &ExternalPaths, window, cx| {
                                            if paths.paths().len() == 1 {
                                                view.accept_paths(
                                                    drop_owner.clone(),
                                                    drop_field.clone(),
                                                    paths.paths().to_vec(),
                                                    window,
                                                    cx,
                                                );
                                            } else {
                                                view.error = "此文件槽每次只接受一个路径。".into();
                                                cx.notify();
                                            }
                                        },
                                    ))
                            }),
                    )
                    .when(!date.is_empty(), |slot| {
                        slot.child(div().pr(px(6.)).child(badge(date.clone(), p)))
                    })
                    .when(
                        date.is_empty()
                            && !empty
                            && (kind == "directory" || owner == "guangdong-price"),
                        |slot| {
                            slot.child(
                                div()
                                    .w(px(150.))
                                    .pr_2()
                                    .truncate()
                                    .text_size(px(11.5))
                                    .text_color(rgb(p.muted))
                                    .child(parent),
                            )
                        },
                    )
                    .when(!empty, |slot| {
                        slot.child(
                            line()
                                .gap_1()
                                .pr(px(6.))
                                .child(
                                    quiet(SharedString::from(format!("open-{key}")), "↗", p, false)
                                        .aria_label(format!("打开{label}"))
                                        .h(px(26.))
                                        .px(px(5.))
                                        .opacity(0.)
                                        .group_hover(group.clone(), |control| control.opacity(1.))
                                        .focus_visible(|control| control.opacity(1.))
                                        .on_click(
                                            cx.listener(move |view, _, _, _| view.open_path(&path)),
                                        ),
                                )
                                .child(
                                    quiet(
                                        SharedString::from(format!("clear-{key}")),
                                        "×",
                                        p,
                                        disabled,
                                    )
                                    .aria_label(format!("清除{label}"))
                                    .h(px(26.))
                                    .px(px(5.))
                                    .opacity(0.)
                                    .group_hover(group, |control| control.opacity(1.))
                                    .focus_visible(|control| control.opacity(1.))
                                    .on_click(cx.listener(
                                        move |view, _, window, cx| {
                                            view.set_field_paths(
                                                &owner,
                                                &clear,
                                                Vec::new(),
                                                window,
                                                cx,
                                            )
                                        },
                                    )),
                                ),
                        )
                    })
            }
            "select" => {
                let mut choices = line()
                    .flex_wrap()
                    .p(px(2.))
                    .rounded(px(8.))
                    .border_1()
                    .border_color(rgb(p.border))
                    .bg(rgb(p.subtle));
                for (index, choice) in rows(&field["choices"]).iter().enumerate() {
                    if key == "summary_type" && choice[0] == "none" {
                        continue;
                    }
                    let option = choice[0].clone();
                    let selected = option == value;
                    let (owner, key) = (owner.clone(), key.clone());
                    choices = choices.child(
                        quiet(
                            SharedString::from(format!("{key}-{index}")),
                            text(&choice[1]).to_owned(),
                            p,
                            disabled,
                        )
                        .h(px(26.))
                        .rounded(px(6.))
                        .when(selected, |button| {
                            button.bg(rgb(p.surface)).font_weight(FontWeight::SEMIBOLD)
                        })
                        .on_click(cx.listener(
                            move |view, _, window, cx| {
                                if !disabled {
                                    view.forms.set(&owner, &key, option.clone(), window, cx);
                                }
                            },
                        )),
                    );
                }
                return div()
                    .flex()
                    .items_center()
                    .w_full()
                    .child(self.labeled_field(label, narrow, p, div().flex().child(choices)));
            }
            _ => line().when_some(self.forms.input(&owner, &key), |row, input| {
                row.child(
                    div().w(px(140.)).child(
                        Input::new(input)
                            .disabled(disabled)
                            .aria_label(label.to_owned()),
                    ),
                )
            }),
        };
        if label.is_empty() {
            body
        } else {
            self.labeled_field(label, narrow, p, body)
        }
    }

    fn labeled_field(&self, label: &str, narrow: bool, p: Palette, body: impl IntoElement) -> Div {
        let width = match self.current.as_str() {
            "report" => 142.,
            "daily-pdf-parser" => 104.,
            _ => 84.,
        };
        Self::label_row_width(label, narrow, p, width, body)
    }

    fn file_card(&self, field: &Value, disabled: bool, p: Palette, cx: &Context<Self>) -> Div {
        let owner = self.current.clone();
        let chosen = field.clone();
        let drop_field = field.clone();
        let drop_owner = owner.clone();
        let values = self.forms.value(&owner, "files", cx);
        let files = rows(&values);
        let title = if owner == "group-upload" {
            "选择能销文件"
        } else {
            "添加文件"
        };
        let extensions = rows(&field["extensions"])
            .iter()
            .map(|ext| format!(".{}", text(ext)))
            .collect::<Vec<_>>()
            .join(" / ");
        let chooser = cx.listener(move |view, _: &ClickEvent, window, cx| {
            if !disabled {
                view.pick_field(chosen.clone(), false, window, cx);
            }
        });
        let matching = owner == "trade-analysis";
        let card = if files.is_empty() {
            column()
                .gap(px(6.))
                .child(
                    column()
                        .id("files-choose")
                        .w_full()
                        .min_h(px(88.))
                        .gap(px(5.))
                        .items_center()
                        .justify_center()
                        .rounded(px(8.))
                        .border_1()
                        .border_dashed()
                        .border_color(rgb(p.strong))
                        .bg(rgb(p.subtle))
                        .role(Role::Button)
                        .aria_label(title)
                        .tab_stop(!disabled)
                        .focusable()
                        .child(icon(
                            "M5 12H4a3 3 0 0 1 0-6 4 4 0 0 1 7-1 3.5 3.5 0 0 1 1 7h-1M8 14V8m-2 2 2-2 2 2",
                            p.secondary,
                        ))
                        .child(
                            div()
                                .font_weight(FontWeight::SEMIBOLD)
                                .child("拖入文件到此处，或点击添加"),
                        )
                        .child(
                            div()
                                .text_size(px(12.))
                                .text_color(rgb(p.muted))
                                .child(extensions),
                        )
                        .when(!disabled, |zone| {
                            zone.cursor_pointer()
                                .hover(|style| {
                                    style.bg(rgb(p.selection)).border_color(rgb(p.accent))
                                })
                                .on_click(chooser)
                        }),
                )
                .when(matching, |card| {
                    card.child(line().child(self.match_button(
                        "自动匹配 D 和 D-2",
                        disabled,
                        p,
                        cx,
                    )))
                })
        } else {
            let clear_owner = owner.clone();
            let clear = field.clone();
            let toolbar = line()
                .gap(px(6.))
                .flex_wrap()
                .child(badge(format!("{} 个文件", files.len()), p))
                .child(div().flex_1())
                .when(matching, |bar| {
                    bar.child(self.match_button("自动匹配 D 和 D-2", disabled, p, cx))
                })
                .child(
                    button("files-choose", format!("+ {title}"), p, false, disabled)
                        .aria_label(title)
                        .on_click(chooser),
                )
                .child(
                    quiet("clear-files", "清空列表", p, disabled).on_click(cx.listener(
                        move |view, _, window, cx| {
                            if !disabled {
                                view.set_field_paths(&clear_owner, &clear, Vec::new(), window, cx);
                            }
                        },
                    )),
                );
            let list = column()
                .id("file-list")
                .max_h(px(200.))
                .overflow_y_scroll()
                .children(files.iter().map(|path| {
                    let path = text(path).to_owned();
                    let name = basename(&path);
                    let owner = owner.clone();
                    let field = field.clone();
                    line()
                        .gap_2()
                        .px_1()
                        .min_h(px(34.))
                        .border_t_1()
                        .border_color(rgb(p.border_subtle))
                        .child(
                            gpui_kit::component::Icon::new(gpui_kit::component::IconName::File)
                                .size(px(16.))
                                .text_color(rgb(p.muted)),
                        )
                        .child(
                            line()
                                .flex_1()
                                .min_w_0()
                                .gap_2()
                                .child(
                                    div()
                                        .truncate()
                                        .font_weight(FontWeight::SEMIBOLD)
                                        .child(name.clone()),
                                )
                                .child(
                                    div()
                                        .min_w_0()
                                        .truncate()
                                        .text_size(px(12.))
                                        .text_color(rgb(p.muted))
                                        .child(path_detail(&path)),
                                ),
                        )
                        .child(
                            quiet(
                                SharedString::from(format!("remove-{path}")),
                                "×",
                                p,
                                disabled,
                            )
                            .aria_label(format!("移除 {name}"))
                            .h(px(24.))
                            .on_click(cx.listener(
                                move |view, _, window, cx| {
                                    if !disabled {
                                        let paths = view.forms.value(&owner, "files", cx);
                                        let paths = rows(&paths)
                                            .iter()
                                            .filter(|item| text(item) != path)
                                            .cloned()
                                            .collect();
                                        view.set_field_paths(&owner, &field, paths, window, cx);
                                    }
                                },
                            )),
                        )
                }));
            column().gap_2().child(toolbar).child(list)
        };
        column().child(card.id("drop-files").when(!disabled, |card| {
            card.can_drop(|drop, _, _| drop.is::<ExternalPaths>())
                .on_drop(cx.listener(move |view, paths: &ExternalPaths, window, cx| {
                    view.accept_paths(
                        drop_owner.clone(),
                        drop_field.clone(),
                        paths.paths().to_vec(),
                        window,
                        cx,
                    );
                }))
        }))
    }

    pub(crate) fn settings_capsule(&self, p: Palette, cx: &Context<Self>) -> Option<Div> {
        let tool = self.current.as_str();
        let checked = |key| self.forms.value(tool, key, cx) == true;
        let (title, label, fields): (_, _, &[(&str, &str)]) = match tool {
            "market-table" | "spot-price" | "power-benefit" | "transaction-info" => (
                "写入保护选项",
                format!(
                    "{}备份{} ⌄",
                    if checked("overwrite") {
                        "覆盖开 · "
                    } else {
                        ""
                    },
                    if checked("create_backup") {
                        "开"
                    } else {
                        "关"
                    }
                ),
                &[
                    ("overwrite", "覆盖非空单元格"),
                    ("create_backup", "写入前生成时间戳备份"),
                ],
            ),
            "group-upload" => (
                "上传选项",
                if checked("force") {
                    "覆盖已上传 ⌄"
                } else {
                    "仅传未上传 ⌄"
                }
                .into(),
                &[("force", "已上传数据也覆盖")],
            ),
            "private-batch-upload" => (
                "上传选项",
                if checked("verify") {
                    "上传后回读 ⌄"
                } else {
                    "跳过回读 ⌄"
                }
                .into(),
                &[("verify", "上传后回读数据状态")],
            ),
            "section-analysis" => (
                "分析与拓扑设置",
                format!(
                    "阈值 {} · 拓扑与检修 ⌄",
                    self.forms
                        .value(tool, "threshold", cx)
                        .as_str()
                        .unwrap_or("80")
                ),
                &[],
            ),
            "guangdong-price" => ("预测参数", "预测参数 ⌄".into(), &[]),
            _ => return None,
        };
        let mut content = column().gap_2().child(heading(title, p)).children(
            fields
                .iter()
                .map(|(key, label)| self.check_field(key, label, false, p, cx)),
        );
        if tool == "section-analysis" {
            content = content
                .child(self.form_field("topology_path", "拓扑名单", false, p, cx))
                .child(self.form_field("output_root", "结果目录", false, p, cx))
                .child(self.form_field("threshold", "价差阈值", false, p, cx))
                .child(
                    line()
                        .gap_2()
                        .child(quiet("edit-topology", "浏览器编辑拓扑", p, false).on_click(
                            cx.listener(|view, _, window, cx| {
                                let files = view.forms.value("section-analysis", "files", cx);
                                let path = match rows(&files) {
                                    [path] => path.clone(),
                                    _ => Value::Null,
                                };
                                view.call(
                                    "ui.section.editor",
                                    json!({"input_path": path}),
                                    window,
                                    cx,
                                    |view, result, window, cx| match result {
                                        Ok(_) if !view.topology_open => {
                                            view.topology_open = true;
                                            view.watch_topology(window, cx);
                                        }
                                        Ok(_) => (),
                                        Err(error) => view.error = error,
                                    },
                                );
                            }),
                        ))
                        .child(
                            quiet("section-login", "检修登录", p, false).on_click(cx.listener(
                                |view, _, window, cx| view.start_action("login", window, cx),
                            )),
                        ),
                );
        } else if tool == "guangdong-price" {
            content = content
                .child(self.form_field("training_months", "训练月数", false, p, cx))
                .child(self.form_field("forecast_days", "预测天数", false, p, cx));
        }
        Some(
            column()
                .relative()
                .child(
                    button("tool-settings", label, p, false, false)
                        .h(px(28.))
                        .rounded_full()
                        .aria_label(title)
                        .on_click(cx.listener(|view, _, _, cx| {
                            view.tool_settings = !view.tool_settings;
                            cx.notify();
                        })),
                )
                .when(self.tool_settings, |capsule| {
                    capsule.child(
                        div().absolute().left_0().top(px(-4.)).child(deferred(
                            anchored()
                                .anchor(Anchor::BottomLeft)
                                .snap_to_window_with_margin(px(8.))
                                .child(
                                    content
                                        .id("tool-settings-panel")
                                        .occlude()
                                        .role(Role::Dialog)
                                        .aria_label(title)
                                        .w(px(if tool == "section-analysis" {
                                            460.
                                        } else {
                                            280.
                                        }))
                                        .p_3()
                                        .rounded(px(8.))
                                        .border_1()
                                        .border_color(rgb(p.border))
                                        .bg(rgb(p.surface))
                                        .shadow_lg()
                                        .on_mouse_down_out(cx.listener(|view, _, _, cx| {
                                            view.tool_settings = false;
                                            cx.notify();
                                        })),
                                ),
                        )),
                    )
                }),
        )
    }

    fn pick_field(&self, field: Value, save: bool, window: &Window, cx: &Context<Self>) {
        let owner = self.current.clone();
        let kind = text(&field["kind"]).to_owned();
        let key = text(&field["key"]).to_owned();
        let title = text(&field["label"]).to_owned();
        let exts: Vec<String> = rows(&field["extensions"])
            .iter()
            .map(|e| text(e).to_owned())
            .collect();
        let current = self.forms.value(&owner, &key, cx);
        let current_str = text(&current).to_owned();
        self.call(
            "ui.dialog.directory",
            json!({"key": format!("{owner}.{key}"), "current": current_str}),
            window,
            cx,
            move |view, result, window, cx| {
                let initial = result
                    .ok()
                    .map(|v| PathBuf::from(text(&v)))
                    .filter(|p| p.is_dir());
                let ext_refs: Vec<&str> = exts.iter().map(String::as_str).collect();
                if save {
                    let filename = std::path::Path::new(&current_str)
                        .file_name()
                        .and_then(|name| name.to_str())
                        .filter(|s| !s.is_empty())
                        .unwrap_or("报价容量.xlsx");
                    let picked = platform::save_file(
                        window,
                        &title,
                        initial.as_deref(),
                        Some(filename),
                        &ext_refs,
                    );
                    cx.spawn_in(window, async move |view, cx| {
                        if let Some(path) = picked.await {
                            let path = if path.extension().is_none() {
                                path.with_extension("xlsx")
                            } else {
                                path
                            };
                            let _ = view.update_in(cx, |view, window, cx| {
                                view.accept_paths(owner, field, vec![path], window, cx);
                            });
                        }
                    })
                    .detach();
                } else if kind == "directory" {
                    let picked = platform::pick_directory(window, &title, initial.as_deref());
                    cx.spawn_in(window, async move |view, cx| {
                        if let Some(path) = picked.await {
                            let _ = view.update_in(cx, |view, window, cx| {
                                view.accept_paths(owner, field, vec![path], window, cx);
                            });
                        }
                    })
                    .detach();
                } else if kind == "files" {
                    let picked =
                        platform::pick_files(window, &title, initial.as_deref(), &ext_refs);
                    cx.spawn_in(window, async move |view, cx| {
                        if let Some(paths) = picked.await {
                            let _ = view.update_in(cx, |view, window, cx| {
                                view.accept_paths(owner, field, paths, window, cx);
                            });
                        }
                    })
                    .detach();
                } else {
                    let picked =
                        platform::pick_file(window, &title, initial.as_deref(), &ext_refs);
                    cx.spawn_in(window, async move |view, cx| {
                        if let Some(path) = picked.await {
                            let _ = view.update_in(cx, |view, window, cx| {
                                view.accept_paths(owner, field, vec![path], window, cx);
                            });
                        }
                    })
                    .detach();
                }
                let _ = view;
            },
        );
    }

    fn accept_paths(
        &mut self,
        owner: String,
        field: Value,
        paths: Vec<PathBuf>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if owner != self.current || self.busy() || paths.is_empty() {
            return;
        }
        if field["kind"] == "directory" && paths.iter().any(|path| !path.is_dir()) {
            self.error = "请选择文件夹。".into();
            cx.notify();
            return;
        }
        let extensions = rows(&field["extensions"]);
        if !extensions.is_empty()
            && paths.iter().any(|path| {
                !path
                    .extension()
                    .and_then(|ext| ext.to_str())
                    .is_some_and(|ext| {
                        extensions
                            .iter()
                            .any(|allowed| ext.eq_ignore_ascii_case(text(allowed)))
                    })
            })
        {
            self.error = format!(
                "{}：请选择 {} 文件。",
                text(&field["label"]),
                extensions.iter().map(text).collect::<Vec<_>>().join(" / ")
            );
            cx.notify();
            return;
        }
        let mut values = if field["kind"] == "files" {
            rows(&self.forms.value(&owner, text(&field["key"]), cx)).to_vec()
        } else {
            Vec::new()
        };
        for path in paths {
            let value = json!(path.to_string_lossy());
            if !values.contains(&value) {
                values.push(value);
            }
        }
        self.set_field_paths(&owner, &field, values, window, cx);
    }

    fn set_field_paths(
        &mut self,
        owner: &str,
        field: &Value,
        paths: Vec<Value>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let key = text(&field["key"]);
        let path = paths.last().map(text).unwrap_or_default();
        let preference = format!("{owner}.{key}");
        let params = if field["kind"] == "files" {
            json!({"key": preference, "paths": paths, "path": path})
        } else {
            json!({"key": preference, "path": path, "directory": field["kind"] == "directory"})
        };
        let value = if field["kind"] == "files" {
            json!(paths)
        } else {
            json!(path)
        };
        self.error.clear();
        self.forms.set(owner, key, value.clone(), window, cx);
        self.call(
            "ui.dialog.remember",
            params,
            window,
            cx,
            |view, result, _, _| {
                if let Err(error) = result {
                    view.error = error;
                }
            },
        );
        if owner == "group-upload" {
            self.forms.set(owner, "_selection", Value::Null, window, cx);
            self.call(
                "ui.group.inspect",
                json!({"files": value}),
                window,
                cx,
                move |view, result, window, cx| {
                    if view.forms.value("group-upload", "files", cx) == value {
                        view.apply_patch("group-upload", result, window, cx);
                    }
                },
            );
        } else if owner == "daily-pdf-parser" && key == "pdf_path" {
            self.forms.set(owner, "output_path", json!(""), window, cx);
            self.forms.set(owner, "_date", Value::Null, window, cx);
            if !path.is_empty() {
                self.daily_pdf(path.to_owned(), window, cx);
            }
        }
    }

    fn daily_pdf(&self, path: String, window: &Window, cx: &Context<Self>) {
        let tool = "daily-pdf-parser";
        let source = json!(path);
        let saved = source.clone();
        self.call(
            "ui.daily.date",
            json!({"path": path}),
            window,
            cx,
            move |view, result, window, cx| {
                if view.forms.value(tool, "pdf_path", cx) == saved {
                    view.apply_patch(tool, result.map(|date| json!({"_date": date})), window, cx);
                }
            },
        );
        if self.forms.value(tool, "mode", cx) != "upload" {
            self.call(
                "ui.daily.output",
                json!({"path": path}),
                window,
                cx,
                move |view, result, window, cx| {
                    if view.forms.value(tool, "pdf_path", cx) == source
                        && text(&view.forms.value(tool, "output_path", cx)).is_empty()
                    {
                        view.apply_patch(
                            tool,
                            result.map(|output| json!({"output_path": output})),
                            window,
                            cx,
                        );
                    }
                },
            );
        }
    }

    fn apply_patch(
        &mut self,
        owner: &str,
        result: Result<Value, String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        match result {
            Ok(Value::Object(patch)) => {
                for (key, value) in patch {
                    self.forms.set(owner, &key, value, window, cx);
                }
            }
            Ok(_) => (),
            Err(error) => self.error = error,
        }
    }

    fn form_extras(&self, mut form: Div, p: Palette, cx: &Context<Self>) -> Div {
        let tool = self.current.as_str();
        if tool == "summary-upload" {
            if let Some(result) = self.summary_preview(&self.values(cx)) {
                let preview = &result["upload_preview"];
                if rows(&preview["groups"]).is_empty() {
                    form = form.child("没有可上传文件。");
                }
                for group in rows(&preview["groups"]) {
                    form = form
                        .child(format!("上传单元 · {}", text(&group["unit"])))
                        .children(
                            rows(&group["files"])
                                .iter()
                                .map(|file| text(file).to_owned()),
                        );
                }
                if preview["mode"] == "both" {
                    form = form.child(format!("汇总输出 · {}", text(&result["output_file"])));
                }
            }
        }
        if tool == "transaction-info" {
            let start = self.forms.value(tool, "start_date", cx);
            let end = self.forms.value(tool, "end_date", cx);
            let actual_end = shift_date(text(&end), -3);
            if !actual_end.is_empty() {
                let actual_start = shift_date(text(&start), -3);
                form = form.child(line().pl(px(94.)).child(badge(
                    format!(
                        "日前 {} 至 {} · 实际 {} 至 {}",
                        start
                            .as_str()
                            .filter(|v| !v.is_empty())
                            .unwrap_or("按表接续"),
                        text(&end),
                        if actual_start.is_empty() {
                            "按表接续"
                        } else {
                            &actual_start
                        },
                        actual_end
                    ),
                    p,
                )));
            }
        }
        for key in ["_summary", "_selection", "_match_info"] {
            let value = self.forms.value(tool, key, cx);
            if !text(&value).is_empty() {
                form = form.child(text(&value).to_owned());
            }
        }
        form
    }

    fn auto_match(&self, window: &Window, cx: &Context<Self>) {
        match self.current.as_str() {
            "report" => {
                let values = self.values(cx);
                self.call(
                    "ui.report.match",
                    json!({"report_date": values["report_date"], "paths": values}),
                    window,
                    cx,
                    move |view, result, window, cx| {
                        if view.forms.value("report", "report_date", cx) != values["report_date"] {
                            return;
                        }
                        let result = result.map(|patch| {
                            let mut matched = patch["matched"].clone();
                            let count = matched.as_object().map_or(0, |items| items.len());
                            let mut info = vec![format!("已匹配 {count}/3 个工作簿。")];
                            for (key, label, offset) in [
                                ("online_workbook", "前一日 Excel", -1),
                                ("day_ahead_workbook", "报告日 Excel", 0),
                                ("daily_workbook", "前两日 Excel", -2),
                            ] {
                                let existing = text(&patch["existing"][key]["date"]);
                                let expected = shift_date(text(&patch["day"]), offset);
                                if matched[key].is_null()
                                    && !existing.is_empty()
                                    && existing != expected
                                {
                                    info.push(format!(
                                        "{label}：已选日期 {existing}，应为 {expected}"
                                    ));
                                }
                            }
                            matched["_match_info"] = json!(info.join("\n"));
                            matched
                        });
                        view.apply_patch("report", result, window, cx);
                    },
                );
            }
            "trade-analysis" => self.call(
                "ui.trade.match",
                json!({}),
                window,
                cx,
                |view, result, window, cx| {
                    let result = result.map(|mut patch| {
                        patch["_match_info"] = json!(
                            rows(&patch["_match_rows"])
                                .iter()
                                .map(|row| {
                                    let path = text(&row["path"]);
                                    format!(
                                        "{}  {}",
                                        text(&row["date"]),
                                        if path.is_empty() { "未找到" } else { path }
                                    )
                                })
                                .collect::<Vec<_>>()
                                .join("\n")
                        );
                        patch
                    });
                    view.apply_patch("trade-analysis", result, window, cx);
                },
            ),
            "group-upload" => self.call(
                "auto_match",
                json!({"tool_id": "group-upload"}),
                window,
                cx,
                |view, result, window, cx| match result {
                    Ok(files) if view.current == "group-upload" && !view.busy() => view
                        .set_field_paths(
                            "group-upload",
                            &json!({"key": "files", "kind": "files"}),
                            rows(&files["files"]).to_vec(),
                            window,
                            cx,
                        ),
                    Err(error) => view.error = error,
                    _ => (),
                },
            ),
            _ => (),
        }
    }

    fn watch_topology(&self, window: &Window, cx: &Context<Self>) {
        let backend = self.backend.clone();
        cx.spawn_in(window, async move |view, cx| {
            loop {
                cx.background_executor()
                    .timer(std::time::Duration::from_secs(1))
                    .await;
                let backend = backend.clone();
                let result = cx
                    .background_spawn(
                        async move { backend.request("ui.section.status", json!({})) },
                    )
                    .await;
                let finished = match &result {
                    Ok(status) => status["closed"] == true,
                    Err(_) => true,
                };
                if view
                    .update_in(cx, |view, window, cx| {
                        if finished {
                            view.topology_open = false;
                        }
                        match result {
                            Ok(status) if status["applied"].is_string() => view.forms.set(
                                "section-analysis",
                                "topology_path",
                                status["applied"].clone(),
                                window,
                                cx,
                            ),
                            Err(error) => {
                                view.error = error;
                                cx.notify();
                            }
                            _ => (),
                        }
                    })
                    .is_err()
                    || finished
                {
                    break;
                }
            }
        })
        .detach();
    }
}
