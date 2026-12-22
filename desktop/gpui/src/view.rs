//! Core shell view synced 1:1 with macOS `gpui-pilot/src/view.rs`,
//! adapted with Windows frameless fused titlebar controls and font stack.
use super::*;
use crate::theme::{
    button, column, control, icon, line, overlay, quiet, shift_date, shortcut, Palette,
    MONO_FONT_FAMILY, UI_FONT_FAMILY,
};
use gpui_kit::component::input::Input;
use std::path::Path;

impl Pilot {
    pub fn open_commands(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.notes = false;
        self.status = false;
        self.date_picker = None;
        self.commands = true;
        self.search
            .update(cx, |input, cx| input.set_value("", window, cx));
        let search = self.search.clone();
        window.on_next_frame(move |window, cx| search.read(cx).focus_handle(cx).focus(window, cx));
        cx.notify();
    }

    fn window_controls(&self, p: Palette, window: &Window, cx: &Context<Self>) -> Div {
        let maximized = window.is_maximized();
        line()
            .flex_shrink_0()
            .self_start()
            .h(px(34.))
            .child(
                line()
                    .id("win-minimize")
                    .w(px(44.))
                    .h_full()
                    .justify_center()
                    .cursor_pointer()
                    .role(Role::Button)
                    .aria_label("最小化")
                    .text_color(rgb(p.secondary))
                    .hover(|s| s.bg(rgb(p.hover)))
                    .child(icon("M3 8h10", p.secondary))
                    .on_click(|_, window, _| window.minimize_window()),
            )
            .child(
                line()
                    .id("win-maximize")
                    .w(px(44.))
                    .h_full()
                    .justify_center()
                    .cursor_pointer()
                    .role(Role::Button)
                    .aria_label(if maximized { "还原窗口" } else { "最大化" })
                    .text_color(rgb(p.secondary))
                    .hover(|s| s.bg(rgb(p.hover)))
                    .child(icon(
                        if maximized {
                            "M5 5h6v6H5ZM7 5V3h6v6h-2"
                        } else {
                            "M3.5 3.5h9v9h-9Z"
                        },
                        p.secondary,
                    ))
                    .on_click(|_, window, _| window.zoom_window()),
            )
            .child(
                line()
                    .id("win-close")
                    .w(px(44.))
                    .h_full()
                    .justify_center()
                    .cursor_pointer()
                    .role(Role::Button)
                    .aria_label("关闭窗口")
                    .text_color(rgb(p.secondary))
                    .hover(|s| s.bg(rgb(0xe81123)).text_color(rgb(0xffffff)))
                    .child(icon("M4 4l8 8M12 4l-8 8", p.secondary))
                    .on_click(cx.listener(|view, _, window, cx| view.close(window, cx))),
            )
    }

    fn sidebar(&self, narrow: bool, p: Palette, cx: &Context<Self>) -> impl IntoElement {
        let mut navigation = column()
            .id("tool-modules")
            .overflow_y_scroll()
            .flex_1()
            .min_h_0()
            .pt(px(2.))
            .px(px(10.));
        let mut last_category = "";
        for tool in rows(&self.boot["catalog"]) {
            let category = text(&tool["category"]);
            if category != last_category {
                navigation = navigation.child(
                    div()
                        .text_size(px(11.))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(rgb(p.muted))
                        .px_2()
                        .pt(px(if last_category.is_empty() { 2. } else { 12. }))
                        .pb_1()
                        .line_height(px(16.))
                        .child(category.to_owned()),
                );
                last_category = category;
            }
            let id = text(&tool["id"]).to_owned();
            let selected = self.current == id;
            navigation = navigation.child(
                line()
                    .id(SharedString::from(id.clone()))
                    .aria_label(text(&tool["name"]).to_owned())
                    .h(px(28.))
                    .flex_shrink_0()
                    .my(px(0.5))
                    .px_2()
                    .rounded(px(6.))
                    .relative()
                    .text_size(px(12.5))
                    .line_height(px(16.))
                    .text_color(rgb(if selected { p.accent } else { p.secondary }))
                    .when(selected, |item| {
                        item.bg(rgb(p.selection))
                            .font_weight(FontWeight::SEMIBOLD)
                            .child(
                                div()
                                    .absolute()
                                    .left_0()
                                    .top(px(5.))
                                    .bottom(px(5.))
                                    .w(px(2.5))
                                    .rounded(px(4.))
                                    .bg(rgb(p.accent)),
                            )
                    })
                    .child(
                        div()
                            .flex_1()
                            .truncate()
                            .child(text(&tool["name"]).to_owned()),
                    )
                    .when_some(self.task_for(&id), |item, task| {
                        item.child(div().size(px(6.5)).rounded_full().bg(rgb(
                            match text(&task["state"]) {
                                "failed" => p.danger,
                                "succeeded" => 0x22c55e,
                                _ if active(task) => p.accent,
                                _ => p.muted,
                            },
                        )))
                    })
                    .cursor_pointer()
                    .role(Role::Button)
                    .focusable()
                    .tab_stop(true)
                    .hover(|item| item.bg(rgb(if selected { p.selection } else { p.hover })))
                    .on_click(cx.listener(move |view, _, window, cx| {
                        if view.current == id && !view.commands {
                            return;
                        }
                        view.navigate(&id, window, cx);
                    })),
            );
        }
        column()
            .w(px(if narrow { 196. } else { 224. }))
            .flex_shrink_0()
            .h_full()
            .bg(rgb(p.sidebar))
            .border_r_1()
            .border_color(rgb(p.border))
            .child(
                line()
                    .h(px(44.))
                    .flex_shrink_0()
                    .pr(px(10.))
                    .child(
                        div()
                            .flex_1()
                            .h_full()
                            .window_control_area(WindowControlArea::Drag),
                    )
                    .child(
                        control("commands", "搜索".into(), p, false, !self.ready)
                            .gap(px(5.))
                            .text_color(rgb(p.muted))
                            .child(icon("M11 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0Zm-1 3 4 4", p.muted))
                            .child("搜索")
                            .child(shortcut("Ctrl+K", p.muted, 0x00000000))
                            .h(px(24.))
                            .px_2()
                            .text_size(px(11.5))
                            .on_click(cx.listener(|view, _, window, cx| {
                                if view.ready {
                                    view.open_commands(window, cx);
                                }
                            })),
                    ),
            )
            .child(navigation)
            .child(self.status_trigger(p, cx))
    }

    fn header(
        &self,
        padding: Pixels,
        p: Palette,
        window: &Window,
        cx: &Context<Self>,
    ) -> impl IntoElement {
        let tool = rows(&self.boot["catalog"])
            .iter()
            .find(|tool| tool["id"] == self.current);
        let title = column()
            .min_w_0()
            .flex_1()
            .px(padding)
            .pt(px(16.))
            .pb(px(13.))
            .gap(px(2.))
            .child(
                line()
                    .gap_2()
                    .h(px(24.))
                    .text_size(px(18.))
                    .font_weight(FontWeight::SEMIBOLD)
                    .child(
                        tool.map(|tool| {
                            if self.current == "wps-writer" {
                                "WPS 写入工具"
                            } else {
                                text(&tool["name"])
                            }
                        })
                        .unwrap_or("正在启动电力工具箱…")
                        .to_owned(),
                    )
                    .when(tool.is_some(), |header| {
                        header.child(
                            button("help", "?", p, false, false)
                                .aria_label("查看口径说明")
                                .size(px(18.))
                                .px_0()
                                .rounded_full()
                                .text_size(px(11.))
                                .text_color(rgb(p.muted))
                                .on_click(cx.listener(|view, _, _, cx| {
                                    view.notes = true;
                                    cx.notify();
                                })),
                        )
                    })
                    .child(
                        div()
                            .flex_1()
                            .h_full()
                            .window_control_area(WindowControlArea::Drag),
                    ),
            )
            .when_some(
                tool.filter(|_| self.current != "wps-writer"),
                |header, tool| {
                    header.child(
                        div()
                            .line_height(px(19.))
                            .truncate()
                            .text_color(rgb(p.muted))
                            .window_control_area(WindowControlArea::Drag)
                            .child(text(&tool["description"]).to_owned()),
                    )
                },
            );
        line()
            .items_start()
            .border_b_1()
            .border_color(rgb(p.border_subtle))
            .child(title)
            .when(self.current == "wps-writer", |header| {
                header.child(
                    div()
                        .pt(px(16.))
                        .pr(px(12.))
                        .child(self.wps_connection(p, cx)),
                )
            })
            .when(self.current == "guangdong-price", |header| {
                header.child(
                    div()
                        .pt(px(16.))
                        .pr(px(12.))
                        .child(self.forecast_switch(p, cx)),
                )
            })
            .child(self.window_controls(p, window, cx))
    }

    pub(crate) fn label_row(label: &str, narrow: bool, p: Palette, body: impl IntoElement) -> Div {
        Self::label_row_width(label, narrow, p, 84., body)
    }

    pub(crate) fn label_row_width(
        label: &str,
        narrow: bool,
        p: Palette,
        width: f32,
        body: impl IntoElement,
    ) -> Div {
        let label = div()
            .w(px(width))
            .flex_shrink_0()
            .text_size(px(12.5))
            .text_color(rgb(p.secondary))
            .child(label.to_owned());
        if narrow {
            column().gap(px(10.)).child(label).child(body)
        } else {
            line()
                .w_full()
                .min_h(px(36.))
                .gap(px(10.))
                .child(label)
                .child(div().flex_1().min_w_0().child(body))
        }
    }

    fn form(&self, narrow: bool, p: Palette, cx: &Context<Self>) -> impl IntoElement {
        let disabled = self.busy() || self.backend.is_disconnected();
        let form = column().max_w(px(720.)).gap(px(10.));
        if self.current == ONLINE {
            return form
                .child(Self::label_row(
                    "导出日期",
                    narrow,
                    p,
                    self.dates_row("导出日期", &self.dates, false, p, cx),
                ))
                .child(
                    div()
                        .pl(px(if narrow { 0. } else { 94. }))
                        .text_size(px(11.5))
                        .text_color(rgb(p.muted))
                        .child("点击日期框弹出双月日历，或直接输入 YYYY-MM-DD。"),
                );
        }
        if self.current != REPORT {
            return form.child(self.tool_form(narrow, p, cx));
        }
        let mut form = form
            .child(
                div()
                    .text_size(px(13.))
                    .text_color(rgb(p.muted))
                    .child("报告日期与来源"),
            )
            .child(Self::label_row(
                "报告日期",
                narrow,
                p,
                line()
                    .w_full()
                    .flex_1()
                    .h(px(32.))
                    .px(px(10.))
                    .rounded(px(8.))
                    .border_1()
                    .border_color(rgb(p.border))
                    .bg(rgb(p.subtle))
                    .text_color(rgb(p.secondary))
                    .child(if self.report_date.is_empty() {
                        "选择 D 日收益表后自动识别".to_owned()
                    } else {
                        self.report_date.clone()
                    }),
            ));
        for (key, label, offset) in SOURCES {
            let path = text(&self.report[key]);
            let title = PathBuf::from(path)
                .file_name()
                .map(|name| name.to_string_lossy().into_owned())
                .unwrap_or_else(|| "点击选择或拖入 .xlsx".into());
            let date = shift_date(&self.report_date, offset);
            let control = line()
                .gap(px(6.))
                .w_full()
                .flex_1()
                .h(px(36.))
                .pr(px(6.))
                .group(key)
                .rounded(px(8.))
                .border_1()
                .border_color(rgb(p.border))
                .when(path.is_empty(), |slot| slot.bg(rgb(p.subtle)))
                .child(
                    line()
                        .h_full()
                        .min_w_0()
                        .flex_1()
                        .px(px(10.))
                        .gap(px(7.))
                        .id(key)
                        .text_color(rgb(if path.is_empty() { p.muted } else { p.text }))
                        .child(
                            gpui_kit::component::Icon::new(if path.is_empty() {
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
                                .aria_label(format!("{label} · 选择路径"))
                                .focusable()
                                .tab_stop(true)
                                .hover(|style| style.bg(rgb(p.selection)))
                                .can_drop(|drop, _, _| drop.is::<ExternalPaths>())
                                .on_drop(cx.listener(
                                    move |view, paths: &ExternalPaths, window, cx| {
                                        if let Some(path) = paths.paths().first() {
                                            view.set_file(key, Some(path.clone()), window, cx);
                                        }
                                    },
                                ))
                                .on_click(cx.listener(move |view, _, window, cx| {
                                    view.select_file(key, window, cx)
                                }))
                        }),
                )
                .when(!date.is_empty(), |row| {
                    row.child(
                        div()
                            .px_2()
                            .rounded(px(6.))
                            .bg(rgb(p.subtle))
                            .text_color(rgb(p.muted))
                            .text_size(px(11.5))
                            .child(date),
                    )
                })
                .child(line().w(px(128.)).flex_shrink_0().justify_end().when(
                    !path.is_empty(),
                    |actions| {
                        actions.child(
                            button(
                                SharedString::from(format!("clear-{key}")),
                                "×",
                                p,
                                false,
                                disabled,
                            )
                            .aria_label(format!("清除{label}"))
                            .size(px(26.))
                            .px_0()
                            .opacity(0.)
                            .group_hover(key, |button| button.opacity(1.))
                            .focus_visible(|button| button.opacity(1.))
                            .on_click(cx.listener(
                                move |view, _, window, cx| view.set_file(key, None, window, cx),
                            )),
                        )
                    },
                ));
            form = form.child(Self::label_row(label, narrow, p, control));
        }
        form
    }

    fn dock(&self, padding: Pixels, p: Palette, cx: &Context<Self>) -> impl IntoElement {
        let task = self
            .recent()
            .filter(|task| !self.submitting || active(task));
        let disabled = self.busy() || self.backend.is_disconnected();
        let mut dock = column()
            .border_t_1()
            .border_color(rgb(p.border))
            .flex_shrink_0();
        if let Some(task) = task {
            let id = text(&task["id"]).to_owned();
            let is_active = active(task);
            let state = match text(&task["state"]) {
                "succeeded" => "已完成",
                "cancelled" => "已取消",
                state => task_label(state),
            };
            let percent = task["progress"]
                .as_f64()
                .map(|value| (value.clamp(0., 1.) * 100.).round());
            let live_state = percent.filter(|_| is_active).map_or_else(
                || state.to_owned(),
                |value| format!("{state} · {value:.0}%"),
            );
            let output = self.logs.get(&id);
            let tail = if active(task) {
                output
                    .and_then(|lines| lines.last())
                    .cloned()
                    .unwrap_or_default()
            } else {
                text(&task["result"]["message"]).to_owned()
            };
            let has_log = active(task) || output.is_some_and(|lines| !lines.is_empty());
            if self.logs_open && has_log {
                dock = dock.child(self.log_drawer(task, output, padding, p, cx));
            }
            let succeeded = task["state"] == "succeeded";
            let failed = task["state"] == "failed";
            let message = if failed {
                text(&task["error"]).to_owned()
            } else {
                tail
            };
            if is_active {
                let preview = message.split_whitespace().collect::<Vec<_>>().join(" ");
                let fill = percent
                    .map(|value| {
                        div()
                            .h_full()
                            .w(relative(value as f32 / 100.))
                            .bg(rgb(p.accent))
                            .into_any_element()
                    })
                    .unwrap_or_else(|| {
                        div()
                            .h_full()
                            .w(relative(0.35))
                            .bg(rgb(p.accent))
                            .with_animation(
                                "indeterminate-progress",
                                Animation::new(std::time::Duration::from_millis(1400)).repeat(),
                                |bar, delta| bar.ml(relative(-0.35 + delta * 1.35)),
                            )
                            .into_any_element()
                    });
                dock = dock.child(
                    div()
                        .h(px(2.5))
                        .bg(rgb(p.border_subtle))
                        .overflow_hidden()
                        .child(fill),
                );
                return dock.child(
                    line()
                        .px(padding)
                        .gap_2()
                        .h(px(49.5))
                        .child(
                            line()
                                .id("live-log")
                                .h(px(34.))
                                .flex_1()
                                .min_w_0()
                                .gap_2()
                                .px(px(10.))
                                .text_size(px(13.))
                                .line_height(px(18.))
                                .rounded(px(8.))
                                .cursor_pointer()
                                .role(Role::Button)
                                .focusable()
                                .tab_stop(true)
                                .aria_label(format!("{live_state} · 查看日志"))
                                .aria_expanded(self.logs_open)
                                .hover(|row| row.bg(rgb(p.subtle)))
                                .child(
                                    div()
                                        .size(px(6.5))
                                        .flex_shrink_0()
                                        .rounded_full()
                                        .bg(rgb(p.accent)),
                                )
                                .child(
                                    div()
                                        .flex_shrink_0()
                                        .whitespace_nowrap()
                                        .font_weight(FontWeight::SEMIBOLD)
                                        .child(live_state),
                                )
                                .child(
                                    div()
                                        .flex_1()
                                        .min_w_0()
                                        .truncate()
                                        .text_color(rgb(p.muted))
                                        .child(if preview.is_empty() {
                                            "暂无运行日志".into()
                                        } else {
                                            preview
                                        }),
                                )
                                .child(div().flex_shrink_0().child(icon("m4 6 4 4 4-4", p.muted)))
                                .on_click(
                                    cx.listener(|view, _, window, cx| view.toggle_log(window, cx)),
                                ),
                        )
                        .child(
                            button(
                                "cancel-task",
                                "取消任务",
                                p,
                                false,
                                task["cancellable"] != true || task["state"] == "cancelling",
                            )
                            .flex_shrink_0()
                            .text_color(rgb(p.danger))
                            .on_click(cx.listener(
                                move |view, _, window, cx| {
                                    view.call(
                                        "cancel",
                                        json!({"task_id": id}),
                                        window,
                                        cx,
                                        |view, result, _, _| {
                                            if let Err(error) = result {
                                                view.error = error;
                                            }
                                        },
                                    );
                                },
                            )),
                        ),
                );
            }
            let mut strip = line()
                .px(padding)
                .gap_2()
                .min_h(px(40.))
                .flex_wrap()
                .map(|strip| {
                    strip.bg(rgb(if failed {
                        if p.surface == 0xffffff {
                            0xfef3f2
                        } else {
                            0x3b1d20
                        }
                    } else if p.surface == 0xffffff {
                        0xf7f9fb
                    } else {
                        0x1e2630
                    }))
                })
                .border_b_1()
                .border_color(rgb(p.border_subtle))
                .text_size(px(11.5))
                .when(!failed, |strip| {
                    strip.child(
                        div()
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(rgb(if succeeded {
                                p.success
                            } else if failed {
                                p.danger
                            } else {
                                p.text
                            }))
                            .child(state),
                    )
                })
                .child(
                    div()
                        .when(failed, |label| label.min_w_0().flex_1())
                        .when(!failed, |label| label.max_w(px(340.)))
                        .truncate()
                        .text_color(rgb(if failed { p.danger } else { p.muted }))
                        .child(message),
                );
            if self.current == "wind-forecast" {
                let thumbnail = task["result"]["artifacts"]["thumbnail"]
                    .as_str()
                    .or_else(|| {
                        rows(&task["outputs"])
                            .iter()
                            .filter_map(Value::as_str)
                            .find(|path| {
                                Path::new(path)
                                    .extension()
                                    .is_some_and(|ext| ext.eq_ignore_ascii_case("png"))
                            })
                    });
                if let Some(path) = thumbnail {
                    let path = PathBuf::from(path);
                    strip = strip.child(
                        line()
                            .id("wind-thumbnail")
                            .role(Role::Button)
                            .focusable()
                            .tab_stop(true)
                            .aria_label("放大风力预测截图")
                            .cursor_pointer()
                            .child(
                                img(path.clone())
                                    .w(px(80.))
                                    .h(px(40.))
                                    .object_fit(ObjectFit::Contain),
                            )
                            .on_click(cx.listener(move |view, _, _, cx| {
                                view.wind_preview = Some(path.clone());
                                cx.notify();
                            })),
                    );
                }
            }
            let mut seen = std::collections::HashSet::new();
            for (index, output) in rows(&task["result"]["outputs"]).iter().enumerate() {
                let path = text(output).to_owned();
                if path.is_empty() || !seen.insert(path.clone()) {
                    continue;
                }
                let name = PathBuf::from(&path)
                    .file_name()
                    .map(|name| name.to_string_lossy().into_owned())
                    .unwrap_or_default();
                strip = strip.child(
                    control(("output", index), name.clone().into(), p, false, false)
                        .gap_2()
                        .child(icon("M4 2h5l3 3v9H4Zm5 0v4h3", p.success))
                        .child(div().truncate().child(name))
                        .h(px(26.))
                        .rounded(px(6.))
                        .text_size(px(11.5))
                        .text_color(rgb(p.success))
                        .bg(rgb(if p.surface == 0xffffff {
                            0xecfdf3
                        } else {
                            0x153123
                        }))
                        .border_color(rgb(if p.surface == 0xffffff {
                            0xbfead0
                        } else {
                            0x2c6344
                        }))
                        .on_click(cx.listener(move |view, _, _, cx| {
                            view.open_path(&path);
                            cx.notify();
                        })),
                );
            }
            let missing = rows(&task["result"]["missing"]);
            if !missing.is_empty() {
                strip = strip.child(div().text_color(rgb(p.warning)).child(format!(
                    "缺少场站：{}",
                    missing.iter().map(text).collect::<Vec<_>>().join("、")
                )));
            }
            let manual_login = failed
                && task["error_detail"]["login_kind"] == "verification"
                && rows(&self.tool()["actions"])
                    .iter()
                    .any(|action| action["id"] == "login");
            dock = dock.child(
                strip
                    .child(div().flex_1())
                    .when(manual_login, |bar| {
                        bar.child(
                            button(
                                "manual-task-login",
                                "打开浏览器人工登录",
                                p,
                                false,
                                disabled,
                            )
                            .h(px(26.))
                            .on_click(cx.listener(
                                move |view, _, window, cx| {
                                    if !disabled {
                                        view.start_action("login", window, cx);
                                    }
                                },
                            )),
                        )
                    })
                    .when(failed && has_log, |bar| {
                        let errors = problem_lines(output);
                        bar.child(
                            quiet("copy-task-error", "复制错误", p, false)
                                .h(px(26.))
                                .on_click(cx.listener(move |view, _, _, cx| {
                                    view.copy_error_lines(&errors, cx)
                                })),
                        )
                    })
                    .when(has_log, |bar| {
                        let label = if self.logs_open {
                            "收起日志"
                        } else if failed {
                            "查看日志"
                        } else {
                            "日志"
                        };
                        bar.child(
                            control("toggle-log", label.into(), p, false, false)
                                .gap(px(5.))
                                .aria_expanded(self.logs_open)
                                .child(icon("m2 4 4 4-4 4m6 0h6", p.secondary))
                                .child(label)
                                .h(px(26.))
                                .border_0()
                                .bg(rgba(0x00000000))
                                .text_size(px(11.5))
                                .on_click(
                                    cx.listener(|view, _, window, cx| view.toggle_log(window, cx)),
                                ),
                        )
                    }),
            );
        }
        if self.busy() {
            if task.is_none() && self.submitting {
                dock = dock.child(line().h(px(52.)).px(padding).child("正在准备…"));
            }
            return dock;
        }
        let mut actions = line().min_h(px(52.)).flex_wrap().px(padding).py_2().gap_2();
        if self.current == "wps-writer" {
            return dock.child(actions.child(self.wps_dock(p, cx)));
        }
        if let Some(capsule) = self.settings_capsule(p, cx) {
            actions = actions.child(capsule);
        }
        if self.current == REPORT {
            actions = actions.child(
                button(
                    "edit-market",
                    if self.manual.is_null() {
                        "手动填写数据"
                    } else {
                        "查看已补录数据"
                    },
                    p,
                    false,
                    disabled,
                )
                .on_click(cx.listener(move |view, _, window, cx| {
                    if !disabled {
                        view.open_editor(window, cx);
                    }
                })),
            );
        }
        if !matches!(
            self.current.as_str(),
            "wps-writer" | "group-upload" | "private-batch-upload"
        ) && self.current != "market-table"
        {
            actions = actions.child(
                control("open-output", self.output_label().into(), p, false, false)
                    .border_0()
                    .bg(rgba(0x00000000))
                    .gap(px(5.))
                    .child(icon("M8 3h5v5m0-5L7 9m5 1v3H3V4h3", p.secondary))
                    .child(self.output_label())
                    .on_click(cx.listener(|view, _, window, cx| view.output_dir(window, cx))),
            );
        }
        let primary = self.main_action();
        for action in rows(&self.tool()["actions"])
            .iter()
            .filter(|action| action["id"] != primary)
        {
            let id = text(&action["id"]).to_owned();
            if (id == "login" && self.current != "wps-writer")
                || id == "inspect"
                || (id == "preview"
                    && self.current == "summary-upload"
                    && self.forms.value(&self.current, "mode", cx) == "summary")
            {
                continue;
            }
            actions = actions.child(
                button(
                    SharedString::from(id.clone()),
                    if self.current == "guangdong-price" && id == "update" {
                        "先补齐总表".to_owned()
                    } else {
                        text(&action["label"]).to_owned()
                    },
                    p,
                    false,
                    disabled,
                )
                .on_click(cx.listener(move |view, _, window, cx| {
                    if !disabled {
                        view.start_action(&id, window, cx);
                    }
                })),
            );
        }
        if let Some(action) = rows(&self.tool()["actions"])
            .iter()
            .find(|action| action["id"] == primary)
        {
            let label = self.run_label(text(&action["label"]), cx);
            actions = actions.child(
                control("start-task", label.clone().into(), p, true, disabled)
                    .gap(px(5.))
                    .child(icon(
                        "m5 3 8 5-8 5Z",
                        if disabled { p.muted } else { p.on_accent },
                    ))
                    .child(label)
                    .child(shortcut(
                        "Ctrl+↩",
                        if disabled { p.muted } else { p.on_accent },
                        0xffffff29,
                    ))
                    .on_click(cx.listener(|view, _, window, cx| view.submit(window, cx))),
            );
        }
        dock.child(actions)
    }

    pub(crate) fn log_drawer(
        &self,
        task: &Value,
        output: Option<&Vec<String>>,
        padding: Pixels,
        p: Palette,
        cx: &Context<Self>,
    ) -> Div {
        let query = self.log_search.read(cx).value();
        let started = text(&task["started_at"]);
        let mut header = format!(
            "模块：{}  版本：{}",
            text(&self.tool()["name"]),
            text(&self.boot["version"])
        );
        if !started.is_empty() {
            header.push_str(&format!("  最近任务开始时间：{started}"));
        }
        let data = output.map(|lines| lines.join("\n")).unwrap_or_default();
        let all = format!("{header}\n{data}");
        let copy = all.clone();
        let errors = problem_lines(output);
        let matches: Vec<_> = all
            .lines()
            .filter(|line| query.is_empty() || line.contains(query.as_ref()))
            .map(str::to_owned)
            .collect();
        column()
            .px(padding)
            .pt_2()
            .pb(px(10.))
            .gap(px(6.))
            .border_b_1()
            .border_color(rgb(p.border))
            .bg(rgb(p.subtle))
            .child(
                line()
                    .gap_2()
                    .child(
                        div()
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_size(px(12.))
                            .child("运行日志"),
                    )
                    .child(
                        line()
                            .h(px(24.))
                            .w(px(164.))
                            .rounded(px(6.))
                            .bg(rgb(p.surface))
                            .border_1()
                            .border_color(rgb(p.border))
                            .child(
                                Input::new(&self.log_search)
                                    .appearance(false)
                                    .aria_label("查找日志"),
                            ),
                    )
                    .when(!query.is_empty(), |bar| {
                        bar.child(
                            div()
                                .text_size(px(11.5))
                                .text_color(rgb(p.muted))
                                .child(format!("匹配 {} 行", matches.len())),
                        )
                    })
                    .when(!self.log_notice.is_empty(), |bar| {
                        bar.child(
                            div()
                                .text_size(px(11.5))
                                .text_color(rgb(p.muted))
                                .child(self.log_notice.clone()),
                        )
                    })
                    .child(div().flex_1())
                    .child(
                        quiet("copy-error", "复制错误", p, false)
                            .h(px(24.))
                            .text_size(px(11.5))
                            .on_click(cx.listener(move |view, _, _, cx| {
                                view.copy_error_lines(&errors, cx)
                            })),
                    )
                    .child(
                        quiet("copy-log", "复制全部", p, false)
                            .h(px(24.))
                            .text_size(px(11.5))
                            .on_click(cx.listener(move |view, _, _, cx| {
                                cx.write_to_clipboard(ClipboardItem::new_string(copy.clone()));
                                view.log_notice = "日志已复制".into();
                                cx.notify();
                            })),
                    )
                    .child(
                        quiet("save-log", "导出", p, false)
                            .h(px(24.))
                            .text_size(px(11.5))
                            .on_click(cx.listener(move |view, _, window, cx| {
                                view.call(
                                    "ui.logs.save",
                                    json!({"tool_id": view.current, "text": all}),
                                    window,
                                    cx,
                                    |view, result, window, cx| match result {
                                        Ok(path) => {
                                            let _ = window.prompt(
                                                PromptLevel::Info,
                                                "保存日志",
                                                Some(&format!("已保存：{}", text(&path))),
                                                &["确定"],
                                                cx,
                                            );
                                        }
                                        Err(error) => view.error = error,
                                    },
                                );
                            })),
                    )
                    .child(
                        quiet("close-log", "×", p, false)
                            .aria_label("收起日志")
                            .px_1()
                            .h(px(24.))
                            .on_click(
                                cx.listener(|view, _, window, cx| view.toggle_log(window, cx)),
                            ),
                    ),
            )
            .child(
                column()
                    .id("execution-log")
                    .track_scroll(&self.log_scroll)
                    .h(px(210.))
                    .px(px(10.))
                    .py_2()
                    .overflow_y_scroll()
                    .text_size(px(11.5))
                    .font_family(MONO_FONT_FAMILY)
                    .rounded(px(6.))
                    .border_1()
                    .border_color(rgb(p.border))
                    .bg(rgb(p.surface))
                    .when(matches.is_empty(), |log| log.child("未找到匹配内容"))
                    .when(query.is_empty() && data.is_empty(), |log| {
                        log.child("暂无运行日志")
                    })
                    .when(!query.is_empty() || !data.is_empty(), |log| {
                        log.children(
                            matches
                                .into_iter()
                                .map(|item| div().flex_shrink_0().child(item)),
                        )
                    }),
            )
    }

    fn copy_error_lines(&mut self, errors: &[String], cx: &mut Context<Self>) {
        self.log_notice = if errors.is_empty() {
            "未发现错误行".into()
        } else {
            cx.write_to_clipboard(ClipboardItem::new_string(errors.join("\n")));
            format!("已复制 {} 行", errors.len())
        };
        cx.notify();
    }

    fn toggle_log(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.logs_open = !self.logs_open;
        if self.logs_open {
            let scroll = self.log_scroll.clone();
            window.on_next_frame(move |window, _| {
                window.on_next_frame(move |window, _| {
                    scroll.scroll_to_bottom();
                    window.refresh();
                });
            });
        }
        cx.notify();
    }

    fn output_label(&self) -> &'static str {
        match self.current.as_str() {
            "spot-price" | "power-benefit" | "transaction-info" => "打开工作簿目录",
            "section-analysis" => "打开结果目录",
            "guangdong-price" => "打开预测目录",
            _ => "打开输出目录",
        }
    }

    fn run_label(&self, fallback: &str, cx: &App) -> String {
        let value = |key| self.forms.value(&self.current, key, cx);
        let mode = value("mode");
        match (self.current.as_str(), text(&mode)) {
            ("transaction-info" | "spot-price", _) => "抓取并更新",
            ("summary-upload", "summary") => "开始汇总",
            ("summary-upload", "upload") => "开始上传",
            ("summary-upload", "both") => "汇总并上传",
            ("daily-pdf-parser", "parse") => "开始解析",
            ("daily-pdf-parser", "upload") => "上传已有文件",
            ("daily-pdf-parser", "both") => "解析并上传",
            ("report", _) => match (value("fetch_data") == true, value("generate_word") == true) {
                (true, true) => "生成 Excel 和 Word",
                (true, false) => "生成 Excel",
                (false, true) => "生成 Word",
                (false, false) => "选择输出后生成",
            },
            _ => fallback,
        }
        .to_owned()
    }

    fn forecast_switch(&self, p: Palette, cx: &Context<Self>) -> Div {
        line()
            .p(px(2.))
            .rounded(px(8.))
            .border_1()
            .border_color(rgb(p.border))
            .bg(rgb(p.subtle))
            .children([(false, "1. 补齐数据总表"), (true, "2. 运行日前预测")].map(
                |(predict, label)| {
                    quiet(label, label, p, self.busy())
                        .h(px(26.))
                        .when(self.forecast_predict == predict, |button| {
                            button.bg(rgb(p.surface)).font_weight(FontWeight::SEMIBOLD)
                        })
                        .on_click(cx.listener(move |view, _, _, cx| {
                            if !view.busy() {
                                view.forecast_predict = predict;
                                cx.notify();
                            }
                        }))
                },
            ))
    }

    fn command_entries(&self, cx: &App) -> Vec<(String, String)> {
        let query = self.search.read(cx).value().trim().to_lowercase();
        let mut commands = vec![
            (
                "update".to_owned(),
                "检查更新".to_owned(),
                "版本".to_owned(),
            ),
            (
                "tasks".to_owned(),
                "任务与状态".to_owned(),
                "历史 日志 账号 诊断".to_owned(),
            ),
            (
                "account".to_owned(),
                "清能网站账号".to_owned(),
                "登录 密码 凭据".to_owned(),
            ),
        ];
        if !text(&self.tool()["description"]).is_empty() || !text(&self.tool()["notes"]).is_empty()
        {
            commands.push((
                "notes".to_owned(),
                format!("查看「{}」说明", text(&self.tool()["name"])),
                "口径 规则 帮助".to_owned(),
            ));
        }
        commands.extend(rows(&self.boot["catalog"]).iter().map(|tool| {
            let id = text(&tool["id"]);
            (id.to_owned(), text(&tool["name"]).to_owned(), id.to_owned())
        }));
        commands
            .into_iter()
            .filter(|(_, label, keywords)| {
                format!("{label} {keywords}")
                    .to_lowercase()
                    .contains(&query)
            })
            .map(|(id, label, _)| (id, label))
            .collect()
    }

    fn run_command(&mut self, id: &str, window: &mut Window, cx: &mut Context<Self>) {
        self.commands = false;
        match id {
            "update" => {
                self.system.tab = system::SystemTab::Diagnostics;
                self.open_system(window, cx);
                self.check_updates(window, cx);
            }
            "tasks" | "account" => {
                self.system.tab = if id == "tasks" {
                    system::SystemTab::Tasks
                } else {
                    system::SystemTab::Account
                };
                self.open_system(window, cx);
            }
            "notes" => self.notes = true,
            tool => self.navigate(tool, window, cx),
        }
        cx.notify();
    }

    pub(crate) fn command_key(
        &mut self,
        key: &str,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> bool {
        if !self.commands || !matches!(key, "enter" | "down") {
            return false;
        }
        if self.search.read(cx).focus_handle(cx).is_focused(window) {
            if let Some((id, _)) = self.command_entries(cx).first() {
                if key == "enter" {
                    self.run_command(id, window, cx);
                } else {
                    self.command_first.focus(window, cx);
                }
            }
            return true;
        }
        false
    }

    fn dialog(&self, p: Palette, cx: &Context<Self>) -> impl IntoElement {
        let tool = self.tool();
        let mut dialog = column()
            .id("tool-dialog")
            .role(Role::Dialog)
            .w(px(540.))
            .p_4()
            .gap_3()
            .rounded(px(11.))
            .bg(rgb(p.surface))
            .shadow_lg()
            .child(
                line()
                    .justify_between()
                    .child(
                        div()
                            .font_weight(FontWeight::SEMIBOLD)
                            .child(if self.notes {
                                "口径说明"
                            } else {
                                "查找工具或操作"
                            }),
                    )
                    .child(
                        quiet("dismiss", "×", p, false)
                            .aria_label("关闭")
                            .w(px(28.))
                            .px_0()
                            .on_click(cx.listener(|view, _, _, cx| {
                                view.commands = false;
                                view.notes = false;
                                cx.notify();
                            })),
                    ),
            );
        if self.notes {
            for message in [text(&tool["description"]), text(&tool["notes"])] {
                if !message.is_empty() {
                    dialog = dialog.child(message.to_owned());
                }
            }
        } else {
            let entries = self.command_entries(cx);
            dialog = dialog
                .child(Input::new(&self.search).aria_label("搜索工具或操作"))
                .when(entries.is_empty(), |dialog| {
                    dialog.child(
                        div()
                            .text_color(rgb(p.muted))
                            .child("没有匹配的工具或操作。"),
                    )
                })
                .child(
                    column()
                        .id("quick-tools")
                        .max_h(px(420.))
                        .overflow_y_scroll()
                        .children(entries.into_iter().enumerate().map(|(index, (id, label))| {
                            quiet(SharedString::from(id.clone()), label, p, false)
                                .justify_start()
                                .w_full()
                                .when(index == 0, |command| {
                                    command.track_focus(&self.command_first)
                                })
                                .on_click(cx.listener(move |view, _, window, cx| {
                                    view.run_command(&id, window, cx)
                                }))
                        })),
                );
        }
        overlay(p).child(dialog.on_mouse_down_out(cx.listener(|view, _, _, cx| {
            view.commands = false;
            view.notes = false;
            cx.notify();
        })))
    }
}

fn problem_lines(output: Option<&Vec<String>>) -> Vec<String> {
    output
        .into_iter()
        .flatten()
        .filter(|line| {
            ["错误", "失败", "Error", "Exception", "Traceback"]
                .iter()
                .any(|needle| line.contains(needle))
        })
        .cloned()
        .collect()
}

pub(crate) fn task_label(state: &str) -> &'static str {
    match state {
        "queued" | "created" => "等待",
        "running" => "运行中",
        "cancelling" => "取消中",
        "succeeded" => "完成",
        "failed" => "失败",
        "cancelled" => "取消",
        _ => "",
    }
}

impl Render for Pilot {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let p = Palette::new(window);
        let narrow = window.viewport_size().width <= px(960.);
        let padding = px(if narrow { 16. } else { 28. });
        line()
            .relative()
            .size_full()
            .items_start()
            .bg(rgb(p.surface))
            .text_color(rgb(p.text))
            .font_family(UI_FONT_FAMILY)
            .text_size(px(13.))
            .line_height(px(18.))
            .child(self.sidebar(narrow, p, cx))
            .child(
                column()
                    .flex_1()
                    .h_full()
                    .min_w_0()
                    .overflow_hidden()
                    .child(self.header(padding, p, window, cx))
                    .when(!self.error.is_empty(), |page| {
                        page.child(
                            div()
                                .mx(padding)
                                .my_2()
                                .p_2()
                                .rounded(px(6.))
                                .text_color(rgb(p.danger))
                                .bg(rgb(p.subtle))
                                .child(self.error.clone()),
                        )
                    })
                    .when(self.ready && self.current == "wps-writer", |page| {
                        page.child(self.render_wps(
                            window.viewport_size().width - px(if narrow { 196. } else { 224. })
                                < px(860.),
                            p,
                            cx,
                        ))
                    })
                    .when(self.current != "wps-writer", |page| {
                        page.child(
                            column()
                                .id(SharedString::from(format!("form-{}", self.current)))
                                .flex_1()
                                .min_h_0()
                                .overflow_y_scroll()
                                .px(padding)
                                .py(px(20.))
                                .when(self.ready, |canvas| canvas.child(self.form(narrow, p, cx))),
                        )
                    })
                    .when(self.ready, |page| page.child(self.dock(padding, p, cx))),
            )
            .when(self.commands || self.notes, |root| {
                root.child(self.dialog(p, cx))
            })
            .when(self.status, |root| root.child(self.system_panel(p, cx)))
            .when(self.system.record.is_some(), |root| {
                root.child(self.task_record(p, cx))
            })
            .children(self.wps_overlay(p, cx))
            .when_some(self.wind_preview.as_ref(), |root, path| {
                root.child(
                    overlay(p).child(
                        column()
                            .w(px(760.))
                            .p_4()
                            .gap_2()
                            .rounded(px(11.))
                            .bg(rgb(p.surface))
                            .child(line().justify_between().child("风力预测截图").child(
                                quiet("close-wind-preview", "关闭", p, false).on_click(
                                    cx.listener(|view, _, _, cx| {
                                        view.wind_preview = None;
                                        cx.notify();
                                    }),
                                ),
                            ))
                            .child(
                                img(path.clone())
                                    .w(px(728.))
                                    .h(px(420.))
                                    .object_fit(ObjectFit::Contain),
                            ),
                    ),
                )
            })
            .when(self.editor.is_some(), |root| {
                root.child(self.render_editor(p, window, cx))
            })
    }
}
