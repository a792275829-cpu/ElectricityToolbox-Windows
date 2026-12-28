use super::*;

const FIELDS: [(&str, &str); 4] = [
    ("history_days", "任务记录（天）"),
    ("success_log_days", "成功日志（天）"),
    ("failure_log_days", "失败及取消日志（天）"),
    ("upload_days", "上传指纹（天）"),
];

pub(super) struct Retention {
    pub(super) open: bool,
    inputs: [Entity<InputState>; 4],
    status: Value,
    pending: bool,
    message: String,
    error: bool,
}

impl Retention {
    pub(super) fn new(window: &mut Window, cx: &mut Context<Pilot>) -> Self {
        Self {
            open: false,
            inputs: std::array::from_fn(|_| cx.new(|cx| InputState::new(window, cx))),
            status: Value::Null,
            pending: false,
            message: String::new(),
            error: false,
        }
    }
}

impl Pilot {
    pub(crate) fn start_retention_timer(&mut self, window: &Window, cx: &mut Context<Self>) {
        self.maintain_tasks("auto", window, cx);
        cx.spawn_in(window, async move |view, cx| loop {
            cx.background_executor()
                .timer(Duration::from_secs(3600))
                .await;
            if view
                .update_in(cx, |view, window, cx| {
                    if !view.closing && !view.system.installing {
                        view.maintain_tasks("auto", window, cx);
                    }
                })
                .is_err()
            {
                break;
            }
        })
        .detach();
    }

    pub(super) fn toggle_retention(&mut self, window: &Window, cx: &mut Context<Self>) {
        let retention = &mut self.system.retention;
        retention.open = !retention.open;
        self.refresh_retention_status(window, cx);
        cx.notify();
    }

    pub(super) fn refresh_retention_status(&mut self, window: &Window, cx: &mut Context<Self>) {
        if self.system.retention.open {
            self.maintain_tasks("status", window, cx);
        }
    }

    fn maintain_tasks(&mut self, action: &'static str, window: &Window, cx: &mut Context<Self>) {
        let retention = &mut self.system.retention;
        if retention.pending {
            return;
        }
        let mut params = json!({"action":action});
        if action == "save" {
            for ((key, label), field) in FIELDS.iter().zip(&retention.inputs) {
                let Ok(days) = field.read(cx).value().trim().parse::<u64>() else {
                    retention.error = true;
                    retention.message = format!("请填写{label}的整数天数。");
                    cx.notify();
                    return;
                };
                params["policy"][*key] = json!(days);
            }
        }
        retention.pending = true;
        if action != "auto" {
            retention.message.clear();
        }
        self.call(
            "tasks.maintenance",
            params,
            window,
            cx,
            move |view, result, window, cx| {
                let retention = &mut view.system.retention;
                retention.pending = false;
                match result {
                    Ok(result) => {
                        let cleaned = result["cleaned"] == true;
                        if retention.status.is_null() || action == "save" {
                            for ((key, _), field) in FIELDS.iter().zip(&retention.inputs) {
                                let days = result["policy"][*key].to_string();
                                field.update(cx, |input, cx| input.set_value(days, window, cx));
                            }
                        }
                        if retention.error {
                            retention.message.clear();
                            retention.error = false;
                        }
                        if action != "auto" {
                            retention.message = match action {
                                "save" => "保留设置已保存。",
                                "clean" if result["deferred"] == true => {
                                    "请等待运行中的任务结束后再清理。"
                                }
                                "clean" => "本次清理已完成。",
                                "export" => "任务诊断报告已导出。",
                                _ => "",
                            }
                            .into();
                        }
                        retention.status = result;
                        if action == "export" {
                            let path = text(&retention.status["path"]).to_owned();
                            view.open_path(&path);
                        } else if view.in_center() && cleaned {
                            view.load_history(window, cx, true);
                        }
                    }
                    Err(error) => {
                        retention.error = true;
                        retention.message = error;
                    }
                }
            },
        );
        cx.notify();
    }

    pub(super) fn retention_form(&self, p: Palette, cx: &Context<Self>) -> Div {
        let retention = &self.system.retention;
        let counts = &retention.status["counts"];
        let last = &retention.status["last_cleanup"];
        let count = |key: &str| counts[key].as_u64().unwrap_or_default();
        let ready = !retention.status.is_null();
        let blocked = retention.pending || !ready;
        column()
            .flex_shrink_0()
            .gap_2()
            .p_3()
            .rounded_md()
            .bg(rgb(p.subtle))
            .when(ready, |body| {
                body.child(format!(
                    "进行中 {} · 待核验 {} · 近 30 天完成 {}、失败 {}、取消 {}",
                    count("active"),
                    count("pending"),
                    count("succeeded"),
                    count("failed"),
                    count("cancelled"),
                ))
                .child(
                    line()
                        .gap_2()
                        .flex_wrap()
                        .children(FIELDS.iter().zip(&retention.inputs).map(
                            |((_, label), field)| {
                                column()
                                    .w(px(135.))
                                    .gap_1()
                                    .child(div().text_color(rgb(p.muted)).child(*label))
                                    .child(Input::new(field).disabled(retention.pending))
                            },
                        )),
                )
            })
            .child(
                div()
                    .text_color(rgb(p.muted))
                    .child("待核验记录与日志长期保留。上传指纹在对应批量上传时清理。"),
            )
            .when(!last.is_null(), |body| {
                body.child(div().text_color(rgb(p.muted)).child(format!(
                    "最近清理 {} · 记录 {} · 日志 {} · 跳过 {}",
                    logs::format_timestamp(text(&last["at"])),
                    last["history"],
                    last["logs"],
                    last["skipped"]
                )))
            })
            .when(retention.status["invalid_policy"] == true, |body| {
                body.child(
                    div()
                        .text_color(rgb(p.warning))
                        .child("保留设置无法读取。请保存设置后再清理。"),
                )
            })
            .child(
                line().gap_2().flex_wrap().children(
                    [
                        ("save", "保存设置"),
                        ("clean", "立即清理"),
                        ("export", "导出任务诊断"),
                    ]
                    .map(|(action, label)| {
                        let disabled = blocked
                            || (action == "clean" && retention.status["invalid_policy"] == true);
                        button(
                            SharedString::from(format!("task-retention-{action}")),
                            label,
                            p,
                            false,
                            disabled,
                        )
                        .when(!disabled, |control| {
                            control.on_click(cx.listener(move |view, _, window, cx| {
                                view.maintain_tasks(action, window, cx)
                            }))
                        })
                    }),
                ),
            )
            .when(retention.pending || !retention.message.is_empty(), |body| {
                body.child(
                    div()
                        .text_color(rgb(if retention.error { p.danger } else { p.muted }))
                        .child(if retention.pending {
                            "正在处理…".into()
                        } else {
                            retention.message.clone()
                        }),
                )
            })
    }
}
