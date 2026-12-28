use super::*;

#[derive(Default)]
pub(super) struct TaskCenter {
    filter: TaskFilter,
    hide_success: bool,
    cursors: Vec<String>,
    next: Option<String>,
    items: Vec<Value>,
    generation: u64,
    loading: bool,
    error: String,
    pub(super) cancel_error: String,
    pub(super) selected: Value,
}

impl TaskCenter {
    fn category(&self) -> &'static str {
        match self.filter {
            TaskFilter::All if self.hide_success => "unsuccessful",
            TaskFilter::All => "all",
            TaskFilter::Attention => "attention",
            TaskFilter::Pending => "pending",
            TaskFilter::Succeeded => "succeeded",
            TaskFilter::Cancelled => "cancelled",
            TaskFilter::Running => "running",
        }
    }
}

pub(super) fn batch_recovery(task: &Value) -> bool {
    task["tool_id"] == "private-batch-upload"
        && task["action"] == "run"
        && !active(task)
        && (task["state"] == "failed" || task["pending_verification"] == true)
}

pub(super) fn failure_kind(task: &Value) -> Option<&'static str> {
    if task["state"] != "failed" {
        return None;
    }
    Some(match text(&task["error_detail"]["code"]) {
        "input" => "输入有误",
        "authentication" => "登录失败",
        "network" => "网络或服务异常",
        "permission" => "权限或文件占用",
        "dependency" => "缺少依赖",
        "interrupted" => "上次执行中断",
        "verification_pending" => "提交结果未确认",
        "external_process" => "外部程序异常",
        _ => return None,
    })
}

impl Pilot {
    pub(crate) fn in_center(&self) -> bool {
        self.system.panel == Some(Panel::History)
    }

    pub(super) fn center_record(&self, id: &str) -> &Value {
        rows(&self.tasks)
            .iter()
            .chain(self.system.center.items.iter())
            .find(|task| task["id"] == id)
            .unwrap_or(&self.system.center.selected)
    }

    pub(crate) fn refresh_history_if_finished(
        &mut self,
        tasks: &Value,
        window: &Window,
        cx: &mut Context<Self>,
    ) {
        if self.in_center()
            && self.system.center.cursors.is_empty()
            && rows(tasks).iter().any(|t| {
                !active(t)
                    && !rows(&self.tasks)
                        .iter()
                        .any(|old| old["id"] == t["id"] && !active(old))
            })
        {
            self.load_history(window, cx, false);
            self.refresh_retention_status(window, cx);
        }
    }

    pub(super) fn load_history(&mut self, window: &Window, cx: &mut Context<Self>, reset: bool) {
        let center = &mut self.system.center;
        if reset {
            center.cursors.clear();
            center.items.clear();
            center.cancel_error.clear();
        }
        center.generation += 1;
        let generation = center.generation;
        center.next = None;
        center.error.clear();
        center.loading = center.filter != TaskFilter::Running;
        cx.notify();
        if !center.loading {
            return;
        }
        let params = json!({"filter":center.category(),"before":center.cursors.last().cloned().unwrap_or_default()});
        self.call(
            "tasks.history",
            params,
            window,
            cx,
            move |view, result, _, _| {
                if generation != view.system.center.generation || !view.in_center() {
                    return;
                }
                let center = &mut view.system.center;
                center.loading = false;
                match result {
                    Ok(mut page) if page["items"].is_array() => {
                        center.next = page["next"].as_str().map(str::to_owned);
                        center.items = std::mem::take(page["items"].as_array_mut().unwrap());
                    }
                    Ok(_) => center.error = "任务历史格式无效".into(),
                    Err(error) => center.error = error,
                }
            },
        );
    }

    pub(crate) fn history_panel(&self, padding: Pixels, p: Palette, cx: &Context<Self>) -> Div {
        let center = &self.system.center;
        let filters = [
            (TaskFilter::All, "全部"),
            (TaskFilter::Running, "进行中"),
            (TaskFilter::Attention, "需关注"),
            (TaskFilter::Pending, "待核实"),
            (TaskFilter::Succeeded, "已完成"),
            (TaskFilter::Cancelled, "已取消"),
        ];
        let tabs = line()
            .gap_1()
            .flex_shrink_0()
            .children(filters.map(|(filter, label)| {
                let selected = center.filter == filter;
                quiet(label, label, p, false)
                    .px_2()
                    .role(Role::Tab)
                    .aria_selected(selected)
                    .when(selected, |tab| {
                        tab.bg(rgb(p.selection))
                            .text_color(rgb(p.accent))
                            .font_weight(FontWeight::SEMIBOLD)
                    })
                    .on_click(cx.listener(move |view, _, window, cx| {
                        view.system.center.filter = filter;
                        view.load_history(window, cx, true);
                    }))
            }))
            .child(div().flex_1())
            .when(center.filter == TaskFilter::All, |bar| {
                bar.child(
                    quiet(
                        "hide-success",
                        if center.hide_success {
                            "显示成功记录"
                        } else {
                            "隐藏成功记录"
                        },
                        p,
                        false,
                    )
                    .on_click(cx.listener(|view, _, window, cx| {
                        view.system.center.hide_success = !view.system.center.hide_success;
                        view.load_history(window, cx, true);
                    })),
                )
            })
            .child(
                quiet("refresh-center", "刷新", p, false).on_click(cx.listener(
                    |view, _, window, cx| {
                        view.refresh(window, cx);
                        view.load_history(window, cx, true);
                        view.refresh_retention_status(window, cx);
                    },
                )),
            );

        let mut list = column()
            .id(SharedString::from(format!(
                "history-{}-{}",
                center.category(),
                center.cursors.len()
            )))
            .flex_1()
            .min_h_0()
            .overflow_y_scroll();
        let mut count = 0;
        if center.cursors.is_empty() {
            let mut live: Vec<_> = rows(&self.tasks)
                .iter()
                .rev()
                .filter(|t| active(t) && center.filter.matches(t))
                .collect();
            live.sort_by_key(|task| task["queue_position"].as_u64().unwrap_or(0));
            for task in live {
                list = list.child(self.center_row(task, p, cx));
                count += 1;
            }
        }
        for item in &center.items {
            let task = self.center_record(text(&item["id"]));
            if !active(task) {
                list = list.child(self.center_row(task, p, cx));
                count += 1;
            }
        }
        if count == 0 && center.error.is_empty() {
            let empty = if center.loading {
                "正在读取任务记录…"
            } else {
                match center.filter {
                    TaskFilter::All if !center.hide_success => "暂无任务记录",
                    TaskFilter::Running => "当前没有运行中的任务",
                    TaskFilter::Attention => "没有需要关注的任务",
                    TaskFilter::Pending => "没有待核实的任务",
                    _ => "没有符合筛选条件的任务",
                }
            };
            list = list.child(
                div()
                    .pt(px(72.))
                    .text_center()
                    .text_color(rgb(p.muted))
                    .child(empty),
            );
        }
        let prev = !center.cursors.is_empty() && !center.loading;
        let next = center.next.is_some() && !center.loading;
        let footer = line()
            .gap_2()
            .flex_shrink_0()
            .border_t_1()
            .border_color(rgb(p.border))
            .pt_3()
            .child(
                div()
                    .text_color(rgb(p.muted))
                    .child(format!("本页 {count} 条")),
            )
            .child(div().flex_1())
            .child(
                quiet("task-retention", "保留与诊断", p, false)
                    .on_click(cx.listener(|view, _, window, cx| view.toggle_retention(window, cx))),
            )
            .when(prev || next || !center.cursors.is_empty(), |bar| {
                bar.child(
                    button("history-prev", "上一页", p, false, !prev).when(prev, |b| {
                        b.on_click(cx.listener(|view, _, window, cx| {
                            view.system.center.cursors.pop();
                            view.system.center.items.clear();
                            view.load_history(window, cx, false);
                        }))
                    }),
                )
                .child(format!("第 {} 页", center.cursors.len() + 1))
                .child(
                    button("history-next", "下一页", p, false, !next).when(next, |b| {
                        b.on_click(cx.listener(|view, _, window, cx| {
                            if let Some(cursor) = view.system.center.next.take() {
                                view.system.center.cursors.push(cursor);
                                view.system.center.items.clear();
                                view.load_history(window, cx, false);
                            }
                        }))
                    }),
                )
            })
            .child(
                button("history-close", "返回工具", p, false, false)
                    .on_click(cx.listener(|view, _, window, cx| view.close_panel(window, cx))),
            );
        column()
            .flex_1()
            .min_h_0()
            .px(padding)
            .py_4()
            .gap_3()
            .child(tabs)
            .when(!center.cancel_error.is_empty(), |body| {
                body.child(
                    div()
                        .text_color(rgb(p.danger))
                        .child(center.cancel_error.clone()),
                )
            })
            .when(!center.error.is_empty(), |body| {
                body.child(div().text_color(rgb(p.danger)).child(center.error.clone()))
            })
            .child(list)
            .when(self.system.retention.open, |body| {
                body.child(self.retention_form(p, cx))
            })
            .child(footer)
    }

    fn center_row(&self, task: &Value, p: Palette, cx: &Context<Self>) -> Div {
        let id = text(&task["id"]).to_owned();
        let state = record_state(task);
        let color = if task["pending_verification"] == true {
            p.warning
        } else if task["state"] == "failed" {
            p.danger
        } else if active(task) {
            p.accent
        } else if completed_successfully(task) {
            p.success
        } else {
            p.muted
        };
        let time = ["started_at", "created_at", "finished_at"]
            .iter()
            .map(|key| logs::format_timestamp(text(&task[*key])))
            .find(|s| !s.is_empty())
            .unwrap_or_default();
        let position = task["queue_position"].as_u64().unwrap_or(0);
        let mut info = Vec::new();
        if position > 0 {
            let level = match text(&task["priority"]) {
                "high" => "加急",
                "low" => "低优先级",
                _ => "普通",
            };
            info.push(format!("第 {position} 位 · {level}"));
            info.push(text(&task["wait_reason"]).to_owned());
        } else if state == "已暂停" {
            info.push("已让出运行名额，空闲后自动继续".into());
        } else if state == "待暂停" {
            info.push("等待安全检查点".into());
        }
        info.push(time);
        if let Some(duration) =
            logs::format_duration(text(&task["started_at"]), text(&task["finished_at"]))
        {
            info.push(duration);
        }
        if active(task) {
            if let Some(progress) = task["progress"].as_f64() {
                info.push(format!("{:.0}%", progress.clamp(0., 1.) * 100.));
            }
        }
        if let Some(kind) = failure_kind(task) {
            info.push(kind.to_owned());
        }
        let summary = crate::view::activity_message(task)
            .lines()
            .next()
            .unwrap_or("")
            .trim();
        if !summary.is_empty() && summary != state {
            info.push(summary.to_owned());
        }
        let resume = batch_recovery(task);
        line()
            .min_w_0()
            .flex_shrink_0()
            .gap_2()
            .border_b_1()
            .border_color(rgb(p.border_subtle))
            .child(
                line()
                    .id(SharedString::from(format!("record-{id}")))
                    .role(Role::Button)
                    .aria_label(format!("{} · {state} · 查看详情", text(&task["name"])))
                    .focusable()
                    .tab_stop(true)
                    .focus_visible(|style| style.bg(rgb(p.selection)))
                    .min_w_0()
                    .flex_1()
                    .gap_3()
                    .px_2()
                    .py(px(12.))
                    .rounded(px(6.))
                    .cursor_pointer()
                    .hover(|style| style.bg(rgb(p.hover)))
                    .child(
                        line()
                            .w(px(66.))
                            .gap_2()
                            .flex_shrink_0()
                            .text_color(rgb(color))
                            .child(div().size(px(7.)).rounded_full().bg(rgb(color)))
                            .child(state),
                    )
                    .child(
                        column()
                            .flex_1()
                            .min_w_0()
                            .gap_1()
                            .child(
                                div()
                                    .truncate()
                                    .font_weight(FontWeight::MEDIUM)
                                    .child(text(&task["name"]).to_owned()),
                            )
                            .child(
                                div()
                                    .truncate()
                                    .text_size(px(12.))
                                    .text_color(rgb(p.secondary))
                                    .child(info.join("   ·   ")),
                            ),
                    )
                    .child(div().px_2().text_color(rgb(p.accent)).child(if resume {
                        "核验与续传 ›"
                    } else {
                        "详情 ›"
                    }))
                    .on_click(cx.listener({
                        let id = id.clone();
                        move |view, _, window, cx| view.open_task_record(id.clone(), window, cx)
                    })),
            )
            .when(position > 0, |row| {
                row.children(
                    [("high", "加急"), ("normal", "普通"), ("low", "降低")]
                        .into_iter()
                        .filter(|(level, _)| task["priority"] != *level)
                        .map(|(level, label)| {
                            let id = id.clone();
                            quiet(
                                SharedString::from(format!("priority-{level}-{id}")),
                                label,
                                p,
                                false,
                            )
                            .on_click(cx.listener(
                                move |view, _, window, cx| {
                                    view.call(
                                        "task.priority",
                                        json!({"task_id": id, "priority": level}),
                                        window,
                                        cx,
                                        |view, result, window, cx| {
                                            view.system.center.cancel_error =
                                                result.err().unwrap_or_default();
                                            view.refresh(window, cx);
                                        },
                                    );
                                },
                            ))
                        }),
                )
            })
            .when(
                active(task) && task["cancellable"] == true && task["state"] != "cancelling",
                |row| {
                    row.child(
                        button(
                            SharedString::from(format!("cancel-{id}")),
                            "取消",
                            p,
                            false,
                            false,
                        )
                        .on_click(cx.listener(
                            move |view, _, window, cx| view.cancel_record(&id, window, cx),
                        )),
                    )
                },
            )
    }
}
