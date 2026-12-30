//! Shared layout, options and task feedback for standard tool pages.
use super::*;

const MARKET_TABLE: &str = "market-table";

pub(super) fn button_palette(mut p: Palette) -> Palette {
    if p.surface == 0xffffff {
        p.accent = 0xcde7fc;
        p.accent_hover = 0xb9ddf9;
        p.on_accent = 0x174f78;
    }
    p
}

pub(super) fn nav_icon(id: &str) -> &'static str {
    match id {
        "online-energy" => "M8 2v8m-3-3 3 3 3-3M2 10v3h12v-3",
        "wind-forecast" => "M2 5h6a2 2 0 1 0-2-2M1 8h11a2 2 0 1 0-2-2M3 11h5a2 2 0 1 1-2 2",
        MARKET_TABLE => "M2 2.5h12v11H2zM2 6h12M2 10h12M6 6v7",
        "spot-price" => "M2 2v12h12M5 10l3-4 2 2 4-5",
        "transaction-info" => "M2 5h12l-3-3m3 9H2l3 3",
        "power-benefit" => "M3 13V8m5 5V3m5 10V6",
        "guangdong-price" => "M1 11l4-4 3 3 6-7m-4 0h4v4",
        "summary-upload" => "M2 6V2h12v4M4 5h5M8 14V8m-3 3 3-3 3 3",
        "daily-pdf-parser" => "M4 2h5l4 4v8H4zM9 2v4h4M6 9h5m-5 2.5h3",
        "power-adjust" => "M2 4h3m3 0h6M2 8h7m3 0h2M2 12h4m3 0h5M5 2.5v3M9 6.5v3M6 10.5v3",
        "trade-analysis" => "M1 8h3l2-6 4 12 2-6h3",
        "section-analysis" => "M6 2h4v4H6zM2 11h4v3H2zm8 0h4v3h-4zM8 6v2.5M4 11V8.5h8V11",
        "market-report" => "M2 3h12v10H2zM5 6h2v3H5zm5 0h1m-1 3h1",
        "report" => "M1 11h14M4 11a4 4 0 0 1 8 0M8 2v2M2.5 4.5l1 1m9 0 1-1M4 14h8",
        "private-batch-upload" => "M2 4l6-3 6 3-6 3zM2 8l6 3 6-3M2 11l6 3 6-3",
        "group-upload" => "M8 14V5m-3 3 3-3 3 3M2 6V2h12v4",
        "wps-writer" => "M2 3h6m-6 0v11h11V9M6 10l1-3 6-6 2 2-6 6z",
        _ => "M2 2h12v12H2z",
    }
}

pub(crate) fn section(title: &str, path: &str, p: Palette) -> Div {
    line()
        .gap_2()
        .child(icon(path, p.accent))
        .child(
            div()
                .font_weight(FontWeight::SEMIBOLD)
                .text_size(px(15.))
                .child(title.to_owned()),
        )
        .child(div().ml_2().flex_1().h(px(1.)).bg(rgb(p.border)))
}

impl Pilot {
    pub(super) fn workspace_shortcuts(&self, p: Palette, cx: &Context<Self>) -> Div {
        let links = [
            (
                "task-history",
                "任务中心",
                "M2 7a6 6 0 1 1 1 5M2 3v4h4M8 5v3l2 1",
                Panel::History,
            ),
            (
                "settings",
                "设置",
                "M2 5h3m3 0h6M2 11h6m3 0h3M5 3.5h3v3H5zM8 9.5h3v3H8z",
                Panel::Settings(SettingsTab::Account),
            ),
        ];
        line()
            .flex_shrink_0()
            .p_2()
            .gap_1()
            .border_t_1()
            .border_color(rgb(p.border))
            .children(links.into_iter().map(|(id, title, path, panel)| {
                let selected = self
                    .system
                    .panel
                    .is_some_and(|open| panel.same_section(open));
                let color = if selected { p.accent } else { p.secondary };
                control(id, title.into(), p, false, false)
                    .aria_expanded(selected)
                    .flex_1()
                    .gap_1()
                    .px_1()
                    .border_0()
                    .bg(rgb(if selected { p.selection } else { p.sidebar }))
                    .text_color(rgb(color))
                    .child(icon(path, color))
                    .child(title)
                    .on_click(cx.listener(move |view, _, window, cx| {
                        if selected {
                            view.close_panel(window, cx);
                        } else {
                            view.open_panel(panel, window, cx);
                        }
                    }))
            }))
    }

    fn option_switch(
        &self,
        key: &'static str,
        title: &'static str,
        description: &'static str,
        p: Palette,
        cx: &Context<Self>,
    ) -> Div {
        let owner = self.current.clone();
        let selected = self.forms.value(&owner, key, cx) == true;
        let disabled = self.busy() || self.backend.is_disconnected();
        let switch = line()
            .id(key)
            .role(Role::CheckBox)
            .aria_selected(selected)
            .aria_label(format!(
                "{title}，{}",
                if selected { "已开启" } else { "已关闭" }
            ))
            .w(px(38.))
            .h(px(22.))
            .rounded_full()
            .p(px(3.))
            .bg(rgb(if selected {
                button_palette(p).accent
            } else {
                p.strong
            }))
            .when(selected, |s| s.justify_end())
            .child(div().size(px(16.)).rounded_full().bg(rgb(if selected {
                button_palette(p).on_accent
            } else {
                p.surface
            })))
            .when(disabled, |s| s.opacity(0.55))
            .when(!disabled, |s| {
                s.cursor_pointer()
                    .focusable()
                    .tab_stop(true)
                    .hover(|style| {
                        style.bg(rgb(if selected {
                            button_palette(p).accent_hover
                        } else {
                            p.muted
                        }))
                    })
                    .focus_visible(|style| style.border_1().border_color(rgb(p.accent)))
                    .on_click(cx.listener(move |view, _, window, cx| {
                        if view.current == owner && !view.busy() && !view.backend.is_disconnected()
                        {
                            view.forms.set(&owner, key, json!(!selected), window, cx);
                        }
                    }))
            });
        line()
            .gap_3()
            .child(
                column().flex_1().gap_1().child(title).child(
                    div()
                        .text_size(px(12.5))
                        .text_color(rgb(p.secondary))
                        .child(description),
                ),
            )
            .child(switch)
    }

    pub(super) fn workspace_form(&self, short: bool, p: Palette, cx: &Context<Self>) -> Div {
        let tool = self.current.as_str();
        let title = match tool {
            "market-report" | "report" => "报告日期与来源",
            "trade-analysis" => "待分析文件",
            "section-analysis" => "节点电价文件",
            "group-upload" => "待上传文件",
            _ => "基础配置",
        };
        let gap = match (short, tool) {
            (true, "spot-price" | "power-benefit") => 7.,
            (true, _) => 10.,
            _ => 16.,
        };
        let form = column()
            .flex_shrink_0()
            .max_w(px(840.))
            .w_full()
            .gap(px(gap))
            .text_size(px(14.))
            .line_height(px(20.))
            .child(section(title, nav_icon(tool), p));
        let mut form = self.form_fields(form, p, cx);
        let checked = |key| self.forms.value(tool, key, cx) == true;
        let options = |title: &'static str| {
            div().mt(px(if short { 2. } else { 12. })).child(section(
                title,
                "M8 1l6 2v4q0 5-6 8-6-3-6-8V3zM5 8l2 2 4-4",
                p,
            ))
        };
        match tool {
            MARKET_TABLE | "spot-price" | "transaction-info" | "power-benefit" => {
                let overwrite = checked("overwrite");
                let backup = checked("create_backup");
                let wind = tool == "power-benefit" && checked("haifeng_selected");
                let warning = !backup && (overwrite || wind);
                let preview = rows(&self.tool()["actions"])
                    .iter()
                    .any(|action| action["id"] == "preview");
                let tone = if warning { p.warning } else { p.accent };
                form = form
                    .child(options("写入选项"))
                    .child(self.option_switch(
                        "overwrite",
                        if tool == "power-benefit" {
                            "覆盖非空单元格（归湖、鮀莲）"
                        } else {
                            "覆盖非空单元格"
                        },
                        if tool == "transaction-info"
                            && text(&self.forms.value(tool, "start_date", cx)).is_empty()
                        {
                            "未填开始日期时，优先补缺并从表尾接续。"
                        } else if overwrite {
                            "用本次获取的数据更新已有内容。"
                        } else {
                            "保留已有内容，只填写空白单元格。"
                        },
                        p,
                        cx,
                    ))
                    .child(self.option_switch(
                        "create_backup",
                        "写入前生成时间戳备份",
                        if backup {
                            "保留更新前的工作簿副本，方便恢复。"
                        } else {
                            "本次更新不会自动创建备份。"
                        },
                        p,
                        cx,
                    ))
                    .child(
                        line()
                            .gap_2()
                            .px_3()
                            .py(px(10.))
                            .rounded(px(7.))
                            .bg(rgb(p.subtle))
                            .text_size(px(13.))
                            .text_color(rgb(tone))
                            .child(icon(
                                "M14 8a6 6 0 1 1-12 0 6 6 0 1 1 12 0M8 7v4M8 5v.1",
                                tone,
                            ))
                            .child(match (warning, preview) {
                                (true, true) => "已允许覆盖，且未开启备份。建议先预览。",
                                (true, false) => {
                                    "已允许覆盖，且未开启备份。更新前请确认工作簿已关闭。"
                                }
                                (false, true) => {
                                    "更新会直接修改原工作簿。请先关闭该文件，预览不会写入。"
                                }
                                (false, false) => {
                                    "更新会直接修改原工作簿。请先关闭需要更新的文件。"
                                }
                            }),
                    );
            }
            "group-upload" => {
                form = form.child(options("上传选项")).child(self.option_switch(
                    "force",
                    "已上传数据也覆盖",
                    if checked("force") {
                        "再次上传时会覆盖已上传的数据。"
                    } else {
                        "仅上传尚未提交的数据。"
                    },
                    p,
                    cx,
                ));
            }
            "private-batch-upload" => {
                form = form.child(options("上传核验")).child(
                    div()
                        .px_3()
                        .py(px(10.))
                        .rounded(px(7.))
                        .bg(rgb(p.subtle))
                        .text_size(px(13.))
                        .text_color(rgb(p.secondary))
                        .child("上传后自动回读。中断后重新选择原文件，确认后先核验，已成功或结果不明的文件不会重复提交。"),
                );
            }
            "report" => {
                form = form
                    .child(options("生成选项"))
                    .child(self.option_switch(
                        "fetch_data",
                        "抓取网站数据并汇总 Excel",
                        "从网站获取数据，更新汇总工作簿。",
                        p,
                        cx,
                    ))
                    .child(self.option_switch(
                        "generate_word",
                        "生成 Word 报告",
                        "根据报告日期和来源文件生成文档。",
                        p,
                        cx,
                    ));
            }
            _ => {}
        }
        if let Some(task) = self.recent().filter(|task| active(task)) {
            let activity = self.task_progress(task, short, p);
            // Keep progress visible on compact windows and long forms.
            if short
                || matches!(
                    tool,
                    "report"
                        | "spot-price"
                        | "power-benefit"
                        | "group-upload"
                        | "private-batch-upload"
                        | "section-analysis"
                        | "trade-analysis"
                        | "summary-upload"
                )
            {
                return column()
                    .flex_shrink_0()
                    .max_w(px(840.))
                    .w_full()
                    .gap_3()
                    .child(activity.mt_0().gap_1())
                    .child(form);
            }
            form = form.child(activity);
        }
        form
    }

    pub(super) fn workspace_status(&self, p: Palette, cx: &Context<Self>) -> Div {
        let tool = self.current.as_str();
        let mut status = line().flex_1().min_w_0().gap_2().flex_wrap();
        if self.backend.is_disconnected() {
            status = status.child(div().text_color(rgb(p.danger)).child("服务已断开"));
        } else if tool == "wps-writer" {
            status = status.child(div().text_color(rgb(p.muted)).child(self.wps_status()));
        } else if tool == "power-adjust" {
            // The station and editable coefficients are already visible in the workspace.
        } else if tool == MARKET_TABLE {
            let (label, color) = if text(&self.forms.value(tool, "workbook", cx)).is_empty() {
                ("请选择市场 Excel", p.secondary)
            } else if self.forms.value(tool, "create_backup", cx) == true {
                ("已开启备份", p.accent)
            } else {
                ("未开启备份", p.warning)
            };
            status = status
                .child(icon("M2 2h10l2 2v10H2zM5 2v4h6V2M5 14V9h6v5", color))
                .child(div().text_color(rgb(color)).child(label));
        } else if matches!(tool, "group-upload" | "private-batch-upload") {
            let files = self.forms.value(tool, "files", cx);
            status = status.child(icon(nav_icon(tool), p.accent)).child(
                div()
                    .text_color(rgb(p.accent))
                    .child(format!("已选 {} 个文件", rows(&files).len())),
            );
        } else {
            status = status.child(
                control("open-output", self.output_label().into(), p, false, false)
                    .border_0()
                    .px_1()
                    .gap_2()
                    .text_color(rgb(p.accent))
                    .child(icon("M1 4h5l2 2h7l-2 7H2zM2 4V2h4l2 2h5v2", p.accent))
                    .child(self.output_label())
                    .on_click(cx.listener(|view, _, window, cx| view.output_dir(window, cx))),
            );
        }
        status
            .when_some(self.settings_capsule(p, cx), |bar, capsule| {
                bar.child(capsule)
            })
            .when_some(self.recent().filter(|task| !active(task)), |bar, task| {
                let label = detail_label(task, self.logs_open);
                let arrow = if self.logs_open {
                    "m4 6 4 4 4-4"
                } else {
                    "m4 10 4-4 4 4"
                };
                bar.when(tool != "power-adjust", |bar| {
                    bar.child(div().mx_1().w(px(1.)).h(px(14.)).bg(rgb(p.border)))
                })
                .child(
                    control("task-details", label.into(), p, false, false)
                        .aria_expanded(self.logs_open)
                        .border_0()
                        .px_1()
                        .gap_1()
                        .text_size(px(13.))
                        .text_color(rgb(p.secondary))
                        .child(label)
                        .child(icon(arrow, p.secondary))
                        .on_click(cx.listener(|view, _, window, cx| view.toggle_log(window, cx))),
                )
            })
    }

    fn task_progress(&self, task: &Value, short: bool, p: Palette) -> Div {
        let mut body = column().gap_2().mt_2().line_height(px(20.)).child(section(
            "执行进度",
            "M14 8a6 6 0 1 1-12 0 6 6 0 1 1 12 0M8 4v4l3 2",
            p,
        ));
        let mut header = line()
            .gap_3()
            .text_size(px(13.))
            .text_color(rgb(p.secondary))
            .child(
                div()
                    .font_weight(FontWeight::MEDIUM)
                    .text_color(rgb(p.accent))
                    .child(activity_title(task, self.tool())),
            );
        let start = text(&task["started_at"]);
        if !start.is_empty() {
            header = header.child(logs::format_timestamp(start));
        }
        body = body.child(header);
        let entries = self
            .logs
            .get(text(&task["id"]))
            .map(Vec::as_slice)
            .unwrap_or_default();
        let events = logs::build_friendly_lines(entries).lines;
        if events.is_empty() {
            let message = text(&task["message"]);
            return body.when(!message.is_empty(), |body| {
                body.child(
                    div()
                        .truncate()
                        .text_color(rgb(p.secondary))
                        .child(message.to_owned()),
                )
            });
        }
        for entry in events
            .into_iter()
            .rev()
            .take(if short { 3 } else { 4 })
            .rev()
        {
            let color = match entry.level {
                logs::LogLevel::Error => p.danger,
                logs::LogLevel::Warning => p.warning,
                logs::LogLevel::Success => p.success,
                _ => p.secondary,
            };
            body = body.child(
                line()
                    .gap_3()
                    .text_size(px(13.))
                    .child(div().text_color(rgb(p.muted)).child(entry.time))
                    .child(
                        div()
                            .flex_1()
                            .truncate()
                            .text_color(rgb(color))
                            .child(entry.text),
                    ),
            );
        }
        body
    }

    pub(super) fn task_details(
        &self,
        task: &Value,
        padding: Pixels,
        p: Palette,
        cx: &Context<Self>,
    ) -> impl IntoElement {
        let message = activity_message(task);
        let header = line()
            .gap_3()
            .flex_wrap()
            .child(
                div()
                    .text_color(rgb(p.accent))
                    .child(activity_title(task, self.tool())),
            )
            .when(!message.is_empty(), |line| {
                line.child(div().text_color(rgb(p.text)).child(message.to_owned()))
            });
        column()
            .id("task-result")
            .max_h(px(if self.current == "wind-forecast" {
                196.
            } else {
                132.
            }))
            .overflow_y_scroll()
            .px(padding)
            .pt_2()
            .gap_1()
            .text_size(px(13.))
            .line_height(px(20.))
            .child(header)
            .children(
                rows(&task["result"]["warnings"])
                    .iter()
                    .filter_map(Value::as_str)
                    .map(|warning| {
                        div()
                            .text_size(px(13.))
                            .text_color(rgb(p.warning))
                            .child(warning.to_owned())
                    }),
            )
            .child(self.finished_strip(task, p, cx))
    }
}

fn detail_label(task: &Value, expanded: bool) -> &'static str {
    if expanded {
        return "收起详情";
    }
    match text(&task["state"]) {
        "failed" => "查看错误",
        "cancelled" => "已取消",
        _ if !rows(&task["result"]["warnings"]).is_empty() => "查看提醒",
        _ => "查看结果",
    }
}

pub(crate) fn activity_message(task: &Value) -> &str {
    let detail = if task["state"] == "failed" {
        text(&task["error"])
    } else {
        text(&task["result"]["message"])
    };
    if detail.is_empty() {
        text(&task["message"])
    } else {
        detail
    }
}

fn activity_title(task: &Value, tool: &Value) -> String {
    let action = match text(&task["action"]) {
        "run" if !text(&tool["name"]).is_empty() => text(&tool["name"]),
        id => rows(&tool["actions"])
            .iter()
            .find(|action| action["id"] == id)
            .map(|action| text(&action["label"]))
            .filter(|label| !label.is_empty())
            .unwrap_or("任务"),
    };
    format!("{action} · {}", crate::system::record_state(task))
}

#[cfg(test)]
mod tests {
    use super::{activity_message, activity_title, detail_label};
    use serde_json::{Value, json};

    #[test]
    fn details_are_available_even_when_a_task_has_no_log() {
        let mut task = json!({"state":"succeeded"});
        assert_eq!(detail_label(&task, false), "查看结果");
        task["result"] = json!({"warnings":["示例提醒"]});
        assert_eq!(detail_label(&task, false), "查看提醒");
        task["state"] = json!("failed");
        assert_eq!(detail_label(&task, false), "查看错误");
        assert_eq!(detail_label(&task, true), "收起详情");
    }

    #[test]
    fn summary_uses_task_snapshot_instead_of_current_form() {
        let mut task =
            json!({"state":"succeeded","message":"任务结束","result":{"message":"预览完成"}});
        assert_eq!(activity_message(&task), "预览完成");
        task["state"] = json!("failed");
        task["error"] = json!("工作簿占用");
        assert_eq!(activity_message(&task), "工作簿占用");
        task["error"] = Value::Null;
        assert_eq!(activity_message(&task), "任务结束");
    }

    #[test]
    fn preview_and_login_cannot_be_mistaken_for_a_write() {
        let tool = json!({"name":"市场表更新","actions":[{"id":"preview","label":"预览（不写入）"},{"id":"login","label":"登录"}]});
        for (action, title) in [
            ("preview", "预览（不写入）"),
            ("login", "登录"),
            ("run", "市场表更新"),
        ] {
            let task = json!({"action":action,"state":"succeeded"});
            assert_eq!(activity_title(&task, &tool), format!("{title} · 完成"));
        }
        assert_eq!(
            activity_title(&json!({"action":"run","state":"failed"}), &tool),
            "市场表更新 · 失败"
        );
        let forecast =
            json!({"name":"广东电价预测","actions":[{"id":"predict","label":"运行日前预测"}]});
        assert_eq!(
            activity_title(&json!({"action":"predict","state":"running"}), &forecast),
            "运行日前预测 · 运行中"
        );
        assert_eq!(
            activity_title(
                &json!({"action":"run","state":"failed"}),
                &json!({"name":"早报生成"})
            ),
            "早报生成 · 失败"
        );
    }
}
