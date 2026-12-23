//! Bottom-left 3-tab system popover (`任务 / 清能账号 / 诊断`), task record modal,
//! and Windows native update integration synced 1:1 with macOS `gpui-pilot/src/system.rs`.
use super::*;
use crate::theme::{button, column, line, overlay, quiet, Palette, MONO_FONT_FAMILY};
use gpui_kit::component::input::Input;
use std::{
    collections::HashSet,
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
    sync::mpsc,
    time::Duration,
};

#[derive(Clone, Copy, Default, PartialEq, Eq)]
pub enum SystemTab {
    #[default]
    Tasks,
    Account,
    Diagnostics,
}

pub struct SystemPanel {
    pub tab: SystemTab,
    pub record: Option<String>,
    all_tasks: bool,
    hidden: HashSet<String>,
    username: Entity<InputState>,
    password: Entity<InputState>,
    loaded: bool,
    saving: bool,
    account_dirty: bool,
    shutdown_after_account_save: bool,
    account_revision: u64,
    account_timer: Option<Task<()>>,
    show_password: bool,
    credentials: Value,
    diagnostics: Value,
    diagnostics_pending: bool,
    issue: usize,
    file_report: String,
    copied: bool,
    editing_account: bool,
    release: Value,
    pub version_status: String,
    pub installing: bool,
    cancel_install: Option<Arc<AtomicBool>>,
}

impl SystemPanel {
    pub fn new(window: &mut Window, cx: &mut Context<Pilot>) -> Self {
        let username = cx.new(|cx| InputState::new(window, cx).placeholder("账号"));
        let password = cx.new(|cx| InputState::new(window, cx).placeholder("密码").masked(true));
        for input in [&username, &password] {
            cx.subscribe_in(
                input,
                window,
                |view, _, event: &InputEvent, window, cx| match event {
                    InputEvent::Change => view.account_edited(window, cx),
                    InputEvent::Blur if view.system.credentials["running"] != true => {
                        view.schedule_account(Duration::from_millis(500), true, window, cx);
                    }
                    InputEvent::PressEnter { .. } => view.save_account(true, window, cx),
                    _ => {}
                },
            )
            .detach();
        }
        Self {
            tab: SystemTab::Tasks,
            record: None,
            all_tasks: false,
            hidden: HashSet::new(),
            username,
            password,
            loaded: false,
            saving: false,
            account_dirty: false,
            shutdown_after_account_save: false,
            account_revision: 0,
            account_timer: None,
            show_password: false,
            credentials: Value::Null,
            diagnostics: Value::Null,
            diagnostics_pending: false,
            issue: 0,
            file_report: String::new(),
            copied: false,
            editing_account: false,
            release: Value::Null,
            version_status: String::new(),
            installing: false,
            cancel_install: None,
        }
    }
}

fn mask_username(username: &str) -> String {
    let username = username.trim();
    if username.chars().count() <= 3 {
        return username.to_owned();
    }
    let first = username.chars().take(2).collect::<String>();
    let last = username
        .chars()
        .skip(username.chars().count() - 2)
        .collect::<String>();
    format!("{first}***{last}")
}

impl Pilot {
    pub fn open_system(&mut self, window: &Window, cx: &mut Context<Self>) {
        self.date_picker = None;
        self.status = true;
        cx.notify();
        if self.system.tab == SystemTab::Diagnostics && self.system.diagnostics.is_null() {
            self.refresh_diagnostics(window, cx);
        }
        if self.system.loaded || self.system.saving {
            return;
        }
        self.system.saving = true;
        self.call(
            "ui.credentials.load",
            json!({}),
            window,
            cx,
            |view, result, window, cx| {
                view.system.saving = false;
                match result {
                    Ok(saved) => {
                        view.system.loaded = true;
                        view.system.username.update(cx, |input, cx| {
                            input.set_value(text(&saved["username"]), window, cx)
                        });
                        view.system.password.update(cx, |input, cx| {
                            input.set_value(text(&saved["password"]), window, cx)
                        });
                        if !text(&saved["username"]).is_empty()
                            && !text(&saved["password"]).is_empty()
                        {
                            view.check_account("ui.credentials.verify", window, cx);
                        } else {
                            view.check_account("ui.credentials.status", window, cx);
                        }
                    }
                    Err(_) => {
                        view.system.credentials = json!({
                            "text": "读取失败，请检查本机账号配置文件",
                            "kind": "error",
                        });
                    }
                }
            },
        );
    }

    fn account_edited(&mut self, window: &Window, cx: &mut Context<Self>) {
        self.system.account_dirty = true;
        self.system.editing_account = true;
        self.system.account_revision += 1;
        if self.system.credentials["running"] == true {
            self.call(
                "ui.credentials.cancel",
                json!({}),
                window,
                cx,
                |_, _, _, _| {},
            );
        }
        self.system.credentials = json!({"text": "账号已修改，等待自动保存", "kind": "neutral"});
        self.schedule_account(Duration::from_secs(1), false, window, cx);
        cx.notify();
    }

    fn schedule_account(
        &mut self,
        delay: Duration,
        leaving: bool,
        window: &Window,
        cx: &mut Context<Self>,
    ) {
        if !self.system.account_dirty && self.system.credentials["text"] != "账号已保存，待验证"
        {
            return;
        }
        self.system.account_timer = Some(cx.spawn_in(window, async move |view, cx| {
            cx.background_executor().timer(delay).await;
            let _ = view.update_in(cx, |view, window, cx| {
                if view.system.account_dirty
                    || view.system.credentials["text"] == "账号已保存，待验证"
                {
                    let focused = view.account_focused(window, cx);
                    view.save_account(leaving && !focused, window, cx);
                }
            });
        }));
    }

    fn account_focused(&self, window: &Window, cx: &App) -> bool {
        self.status
            && self.system.tab == SystemTab::Account
            && [&self.system.username, &self.system.password]
                .iter()
                .any(|input| input.read(cx).focus_handle(cx).is_focused(window))
    }

    pub(crate) fn flush_account_before_shutdown(
        &mut self,
        window: &Window,
        cx: &mut Context<Self>,
    ) -> bool {
        self.system.account_timer.take();
        if !self.system.account_dirty || self.account_values(cx).is_none() {
            return false;
        }
        self.system.shutdown_after_account_save = true;
        self.save_account(false, window, cx);
        true
    }

    fn account_values(&self, cx: &App) -> Option<Value> {
        let username = self.system.username.read(cx).value();
        let password = self.system.password.read(cx).value();
        (!username.trim().is_empty() && !password.is_empty())
            .then(|| json!({ "username": username.as_ref(), "password": password.as_ref() }))
    }

    fn save_account(&mut self, verify: bool, window: &Window, cx: &mut Context<Self>) {
        if !self.system.loaded || self.system.saving {
            return;
        }
        let Some(values) = self.account_values(cx) else {
            if verify {
                self.system.credentials = json!({
                    "text": "账号和密码需填写完整，尚未保存",
                    "kind": "error",
                });
                cx.notify();
            }
            return;
        };
        if !self.system.account_dirty {
            if verify {
                self.check_account("ui.credentials.verify", window, cx);
            }
            return;
        }
        self.system.saving = true;
        let revision = self.system.account_revision;
        self.call(
            "ui.credentials.save",
            values,
            window,
            cx,
            move |view, result, window, cx| {
                view.system.saving = false;
                let shutting_down = std::mem::take(&mut view.system.shutdown_after_account_save);
                if view.system.account_revision != revision {
                    if shutting_down {
                        view.shutdown(window, cx);
                    } else {
                        view.schedule_account(Duration::from_secs(1), false, window, cx);
                    }
                    return;
                }
                match result {
                    Ok(status) => {
                        view.system.account_dirty = false;
                        view.system.credentials = status;
                        if shutting_down {
                            view.shutdown(window, cx);
                        } else if verify || !view.account_focused(window, cx) {
                            view.check_account("ui.credentials.verify", window, cx);
                        }
                    }
                    Err(_) => {
                        view.system.credentials = json!({
                            "text": "保存失败，请检查本机文件写入权限",
                            "kind": "error",
                            "retry": true,
                        });
                        if shutting_down {
                            view.system.tab = SystemTab::Account;
                            view.open_system(window, cx);
                        }
                    }
                }
            },
        );
    }

    fn check_account(&mut self, method: &'static str, window: &Window, cx: &mut Context<Self>) {
        if method == "ui.credentials.verify" {
            if self.system.credentials["running"] == true {
                return;
            }
            self.system.credentials = json!({
                "text": "正在验证账号…",
                "kind": "pending",
                "running": true,
            });
            cx.notify();
        }
        let revision = self.system.account_revision;
        self.call(
            method,
            json!({}),
            window,
            cx,
            move |view, result, window, cx| {
                if view.system.account_revision != revision || view.system.account_dirty {
                    return;
                }
                view.system.credentials = result.unwrap_or_else(|_| {
                    json!({
                        "text": "验证状态读取失败，请重试",
                        "kind": "error",
                        "retry": true,
                    })
                });
                if view.system.credentials["kind"] == "valid" {
                    view.system.editing_account = false;
                    view.system.show_password = false;
                    view.system
                        .password
                        .update(cx, |input, cx| input.set_masked(true, window, cx));
                }
                if view.system.credentials["running"] == true {
                    cx.spawn_in(window, async move |view, cx| {
                        cx.background_executor()
                            .timer(Duration::from_millis(350))
                            .await;
                        let _ = view.update_in(cx, |view, window, cx| {
                            if view.system.account_revision == revision
                                && view.system.credentials["running"] == true
                            {
                                view.check_account("ui.credentials.status", window, cx);
                            }
                        });
                    })
                    .detach();
                }
            },
        );
    }

    pub fn status_trigger(&self, p: Palette, cx: &Context<Self>) -> Div {
        let count = rows(&self.tasks).iter().filter(|task| active(task)).count();
        let error = self.system.credentials["kind"] == "error";
        let manual = self.system.credentials["kind"] == "manual";
        let has_update = !self.system.release.is_null();
        let (label, dot) = if count > 0 {
            (format!("{count} 运行中"), p.accent)
        } else if error {
            ("账号待核对".into(), p.danger)
        } else if manual {
            ("需人工登录".into(), 0xf59e0b)
        } else if has_update {
            ("有新版本".into(), 0xf59e0b)
        } else {
            ("就绪".into(), 0x22c55e)
        };
        column()
            .pt_2()
            .pb(px(10.))
            .px(px(10.))
            .flex_shrink_0()
            .border_t_1()
            .border_color(rgb(p.border_subtle))
            .child(
                line()
                    .id("system-status-trigger")
                    .role(Role::Button)
                    .aria_label("系统状态与设置")
                    .focusable()
                    .tab_stop(true)
                    .h(px(30.))
                    .px_2()
                    .gap(px(7.))
                    .rounded(px(6.))
                    .cursor_pointer()
                    .text_size(px(12.))
                    .text_color(rgb(p.secondary))
                    .when(self.status, |pill| pill.bg(rgb(p.surface)))
                    .hover(|pill| pill.bg(rgb(p.surface)))
                    .child(div().size(px(6.5)).rounded_full().bg(rgb(dot)))
                    .child(div().flex_1().truncate().child(label))
                    .child(
                        div()
                            .text_size(px(11.))
                            .text_color(rgb(p.muted))
                            .child(format!("v{}", text(&self.boot["version"]))),
                    )
                    .on_click(cx.listener(|view, _, window, cx| {
                        if view.status {
                            view.status = false;
                            cx.notify();
                        } else {
                            view.open_system(window, cx);
                        }
                    })),
            )
    }

    fn task_list(&self, p: Palette, cx: &Context<Self>) -> Div {
        let tasks: Vec<_> = rows(&self.tasks)
            .iter()
            .rev()
            .filter(|task| !self.system.hidden.contains(text(&task["id"])))
            .collect();
        let limit = if self.system.all_tasks {
            tasks.len()
        } else {
            10
        };
        let mut list = column().gap_1();
        for task in tasks.iter().take(limit) {
            let id = text(&task["id"]).to_owned();
            let time = text(&task["started_at"])
                .get(11..19)
                .or_else(|| text(&task["created_at"]).get(11..19))
                .unwrap_or_default();
            let name = text(&task["name"]);
            let state = crate::view::task_label(text(&task["state"]));
            list = list.child(
                line()
                    .min_w_0()
                    .gap_1()
                    .child(
                        line()
                            .id(SharedString::from(format!("record-{id}")))
                            .flex_1()
                            .min_w_0()
                            .h(px(30.))
                            .px_2()
                            .gap_2()
                            .justify_between()
                            .rounded(px(6.))
                            .cursor_pointer()
                            .focusable()
                            .tab_stop(true)
                            .role(Role::Button)
                            .aria_label(format!("{state} · {name}"))
                            .hover(|row| row.bg(rgb(p.hover)))
                            .child(
                                div()
                                    .min_w_0()
                                    .truncate()
                                    .child(format!("{state} · {name}")),
                            )
                            .child(
                                div()
                                    .text_size(px(11.))
                                    .text_color(rgb(p.muted))
                                    .child(time.to_owned()),
                            )
                            .on_click(cx.listener({
                                let id = id.clone();
                                move |view, _, _, cx| {
                                    view.system.record = Some(id.clone());
                                    view.status = false;
                                    cx.notify();
                                }
                            })),
                    )
                    .when(active(task) && task["cancellable"] == true, |row| {
                        row.child(
                            quiet(SharedString::from(format!("cancel-{id}")), "取消", p, false)
                                .h(px(26.))
                                .on_click(cx.listener(move |view, _, window, cx| {
                                    view.cancel_record(&id, window, cx)
                                })),
                        )
                    }),
            );
        }
        column()
            .gap_2()
            .when(tasks.is_empty(), |view| {
                view.child(
                    div()
                        .py_3()
                        .text_center()
                        .text_color(rgb(p.muted))
                        .child("暂无运行记录"),
                )
            })
            .child(list)
            .child(
                line()
                    .justify_end()
                    .gap_1()
                    .flex_wrap()
                    .when(tasks.len() > 10, |bar| {
                        bar.child(
                            quiet(
                                "all-tasks",
                                if self.system.all_tasks {
                                    "仅看最近 10 条".to_owned()
                                } else {
                                    format!("查看全部 ({})", tasks.len())
                                },
                                p,
                                false,
                            )
                            .on_click(cx.listener(|view, _, _, cx| {
                                view.system.all_tasks = !view.system.all_tasks;
                                cx.notify();
                            })),
                        )
                    })
                    .when(
                        tasks.iter().any(|task| task["state"] == "succeeded"),
                        |bar| {
                            bar.child(quiet("hide-success", "隐藏成功记录", p, false).on_click(
                                cx.listener(|view, _, _, cx| {
                                    view.system.hidden.extend(
                                        rows(&view.tasks)
                                            .iter()
                                            .filter(|task| task["state"] == "succeeded")
                                            .map(|task| text(&task["id"]).to_owned()),
                                    );
                                    cx.notify();
                                }),
                            ))
                        },
                    ),
            )
    }

    fn cancel_record(&self, id: &str, window: &Window, cx: &Context<Self>) {
        self.call(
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
    }

    pub fn task_record(&self, p: Palette, cx: &Context<Self>) -> impl IntoElement {
        let task = rows(&self.tasks)
            .iter()
            .find(|task| task["id"].as_str() == self.system.record.as_deref())
            .unwrap_or(&Value::Null);
        let id = text(&task["id"]).to_owned();
        let owner = text(&task["tool_id"]).to_owned();
        let failed = task["state"] == "failed" && !owner.is_empty();
        let review_wps = failed && owner == "wps-writer" && task["action"] == "run";
        let can_retry = task["can_retry"] == true && !owner.is_empty();
        let log = self
            .logs
            .get(&id)
            .map(|lines| lines.join("\n"))
            .unwrap_or_default();
        overlay(p).child(
            column()
                .w(px(650.))
                .gap_3()
                .p_4()
                .rounded(px(11.))
                .bg(rgb(p.surface))
                .shadow_lg()
                .child(
                    line()
                        .justify_between()
                        .child(
                            div()
                                .font_weight(FontWeight::SEMIBOLD)
                                .child(text(&task["name"]).to_owned()),
                        )
                        .child(
                            quiet("close-record", "关闭", p, false).on_click(cx.listener(
                                |view, _, _, cx| {
                                    view.system.record = None;
                                    cx.notify();
                                },
                            )),
                        ),
                )
                .child(format!(
                    "{} · {}",
                    crate::view::task_label(text(&task["state"])),
                    text(&task["started_at"])
                ))
                .when(failed, |panel| {
                    panel.child(
                        div()
                            .text_color(rgb(p.danger))
                            .child(text(&task["error"]).to_owned()),
                    )
                })
                .child(text(&task["result"]["message"]).to_owned())
                .children(
                    rows(&task["result"]["outputs"])
                        .iter()
                        .enumerate()
                        .map(|(i, value)| {
                            let path = text(value).to_owned();
                            button(
                                ("record-output", i),
                                Path::new(&path)
                                    .file_name()
                                    .map(|name| name.to_string_lossy().into_owned())
                                    .unwrap_or_default(),
                                p,
                                false,
                                false,
                            )
                            .on_click(cx.listener(
                                move |view, _, _, cx| {
                                    view.open_path(&path);
                                    cx.notify();
                                },
                            ))
                        }),
                )
                .when(!log.is_empty(), |panel| {
                    panel.child(
                        column()
                            .id("record-log")
                            .max_h(px(280.))
                            .overflow_y_scroll()
                            .bg(rgb(p.subtle))
                            .p_3()
                            .text_size(px(11.5))
                            .font_family(MONO_FONT_FAMILY)
                            .child(log),
                    )
                })
                .child(
                    line()
                        .gap_2()
                        .justify_end()
                        .when(can_retry || review_wps, |bar| {
                            bar.child(
                                button(
                                    "retry-record",
                                    if review_wps {
                                        "前往 WPS 核对结果"
                                    } else {
                                        "重试任务"
                                    },
                                    p,
                                    false,
                                    false,
                                )
                                .on_click(cx.listener({
                                    let id = id.clone();
                                    move |view, _, window, cx| {
                                        view.system.record = None;
                                        view.navigate(&owner, window, cx);
                                        if can_retry {
                                            view.retry_task(id.clone(), window, cx);
                                        }
                                    }
                                })),
                            )
                        })
                        .when(active(task) && task["cancellable"] == true, |bar| {
                            bar.child(
                                button("cancel-record", "取消任务", p, false, false).on_click(
                                    cx.listener(move |view, _, window, cx| {
                                        view.cancel_record(&id, window, cx)
                                    }),
                                ),
                            )
                        }),
                ),
        )
    }

    fn refresh_diagnostics(&mut self, window: &Window, cx: &mut Context<Self>) {
        if self.system.diagnostics_pending {
            return;
        }
        self.system.diagnostics_pending = true;
        self.system.copied = false;
        self.call(
            "ui.diagnostics",
            json!({}),
            window,
            cx,
            |view, result, _, _| {
                view.system.diagnostics_pending = false;
                view.system.diagnostics = result.unwrap_or_else(|error| json!({"summary": error}));
                view.system.issue = 0;
            },
        );
        cx.notify();
    }

    fn diagnose_file(&self, window: &Window, cx: &Context<Self>) {
        let picker = platform::pick_file(window, "检查文件", None, &[]);
        cx.spawn_in(window, async move |view, cx| {
            if let Some(path) = picker.await {
                let _ = view.update_in(cx, |view, window, cx| {
                    view.call(
                        "ui.diagnostics",
                        json!({"path": path}),
                        window,
                        cx,
                        |view, result, _, _| {
                            view.system.file_report = result
                                .map(|data| text(&data["summary"]).to_owned())
                                .unwrap_or_else(|error| error);
                        },
                    );
                });
            }
        })
        .detach();
    }

    pub fn system_panel(&self, p: Palette, cx: &Context<Self>) -> impl IntoElement {
        let installed = updater::can_install(&self.paths);
        let pending = self.system.credentials["running"] == true;
        let busy = self.system.saving || self.system.installing;
        let blocked = !self.system.loaded || busy;
        let username = self.system.username.read(cx).value();
        let show_account = self.system.editing_account
            || username.is_empty()
            || self.system.password.read(cx).value().is_empty()
            || self.system.credentials["kind"] == "error";
        let login_task = rows(&self.tasks)
            .iter()
            .rev()
            .find(|task| task["tool_id"] == self.current.as_str());
        let needs_login = self.system.credentials["kind"] == "manual"
            || login_task.is_some_and(|task| {
                task["state"] == "failed" && task["error_detail"]["login_kind"] == "verification"
            });
        let can_login = !pending
            && needs_login
            && rows(&self.tool()["actions"])
                .iter()
                .any(|action| action["id"] == "login")
            && !matches!(self.current.as_str(), "wps-writer" | "section-analysis");
        let account = column()
            .gap_2()
            .when(!show_account, |form| {
                form.child(
                    line()
                        .justify_between()
                        .gap_2()
                        .p_2()
                        .rounded(px(8.))
                        .bg(rgb(p.subtle))
                        .child(
                            column()
                                .min_w_0()
                                .child(
                                    div()
                                        .text_size(px(11.5))
                                        .text_color(rgb(p.muted))
                                        .child("清能网站账号"),
                                )
                                .child(div().truncate().child(mask_username(&username))),
                        )
                        .child(quiet("edit-account", "修改", p, busy).h(px(26.)).on_click(
                            cx.listener(|view, _, _, cx| {
                                view.system.editing_account = true;
                                cx.notify();
                            }),
                        )),
                )
            })
            .when(show_account, |form| {
                form.child(Self::label_row(
                    "账号",
                    false,
                    p,
                    div().flex_1().min_w_0().child(
                        Input::new(&self.system.username)
                            .disabled(!self.system.loaded || self.system.installing)
                            .aria_label("清能账号"),
                    ),
                ))
                .child(Self::label_row(
                    "密码",
                    false,
                    p,
                    div().flex_1().min_w_0().child(
                        Input::new(&self.system.password)
                            .disabled(!self.system.loaded || self.system.installing)
                            .aria_label("清能密码"),
                    ),
                ))
                .child(
                    quiet(
                        "show-account-password",
                        if self.system.show_password {
                            "☑ 显示密码"
                        } else {
                            "☐ 显示密码"
                        },
                        p,
                        blocked,
                    )
                    .role(Role::CheckBox)
                    .aria_label("显示密码")
                    .aria_selected(self.system.show_password)
                    .justify_start()
                    .on_click(cx.listener(move |view, _, window, cx| {
                        if !blocked {
                            view.system.show_password = !view.system.show_password;
                            let masked = !view.system.show_password;
                            view.system.password.update(cx, |input, cx| {
                                input.set_masked(masked, window, cx);
                            });
                            cx.notify();
                        }
                    })),
                )
            })
            .child(
                div()
                    .text_size(px(11.5))
                    .text_color(rgb(match text(&self.system.credentials["kind"]) {
                        "error" => p.danger,
                        "valid" => p.success,
                        _ => p.muted,
                    }))
                    .child(text(&self.system.credentials["text"]).to_owned()),
            )
            .child(
                line()
                    .gap_1()
                    .flex_wrap()
                    .when(
                        self.system.credentials["retry"] == true && !pending,
                        |bar| {
                            bar.child(quiet("check-account", "重试验证", p, blocked).on_click(
                                cx.listener(move |view, _, window, cx| {
                                    if !blocked {
                                        view.save_account(true, window, cx);
                                    }
                                }),
                            ))
                        },
                    )
                    .when(pending, |bar| {
                        bar.child(quiet("cancel-account", "停止验证", p, false).on_click(
                            cx.listener(|view, _, window, cx| {
                                view.check_account("ui.credentials.cancel", window, cx)
                            }),
                        ))
                    })
                    .when(can_login, |bar| {
                        bar.child(
                            quiet("manual-login", "打开登录窗口", p, self.busy()).on_click(
                                cx.listener(|view, _, window, cx| {
                                    view.status = false;
                                    view.start_action("login", window, cx);
                                }),
                            ),
                        )
                    }),
            );
        let issues = rows(&self.system.diagnostics["issues"]);
        let errors = issues
            .iter()
            .filter(|issue| issue["status"] == "error")
            .count();
        let label = if self.system.diagnostics_pending {
            "正在检查…".into()
        } else if errors > 0 {
            format!("× 发现 {errors} 项异常")
        } else if !issues.is_empty() {
            format!("! 有 {} 项提醒", issues.len())
        } else if self.system.diagnostics.is_null() {
            "尚未检查".into()
        } else {
            "✓ 环境正常".into()
        };
        let mut diagnostics = column().gap_2().child(
            line()
                .justify_between()
                .child(div().font_weight(FontWeight::SEMIBOLD).child(label))
                .child(
                    quiet(
                        "diagnostics",
                        "重新检查",
                        p,
                        self.system.diagnostics_pending,
                    )
                    .h(px(26.))
                    .on_click(
                        cx.listener(|view, _, window, cx| view.refresh_diagnostics(window, cx)),
                    ),
                ),
        );
        if !issues.is_empty() {
            diagnostics = diagnostics
                .child(
                    column()
                        .id("diagnostic-issues")
                        .max_h(px(100.))
                        .overflow_y_scroll()
                        .children(issues.iter().enumerate().map(|(index, issue)| {
                            quiet(
                                ("issue", index),
                                format!(
                                    "{} {}",
                                    if issue["status"] == "error" {
                                        "×"
                                    } else {
                                        "!"
                                    },
                                    text(&issue["name"])
                                ),
                                p,
                                false,
                            )
                            .h(px(26.))
                            .justify_start()
                            .when(self.system.issue == index, |row| row.bg(rgb(p.selection)))
                            .on_click(cx.listener(
                                move |view, _, _, cx| {
                                    view.system.issue = index;
                                    cx.notify();
                                },
                            ))
                        })),
                )
                .child(
                    div().text_color(rgb(p.muted)).child(
                        issues
                            .get(self.system.issue)
                            .map(|issue| text(&issue["detail"]))
                            .unwrap_or_default()
                            .to_owned(),
                    ),
                );
        }
        diagnostics = diagnostics
            .child(
                line()
                    .gap_2()
                    .child(
                        button("diagnose-file", "检查文件…", p, false, false).on_click(
                            cx.listener(|view, _, window, cx| view.diagnose_file(window, cx)),
                        ),
                    )
                    .child(
                        button(
                            "copy-diagnostics",
                            "复制报告",
                            p,
                            false,
                            self.system.diagnostics.is_null(),
                        )
                        .on_click(cx.listener(|view, _, _, cx| {
                            let summary = text(&view.system.diagnostics["summary"]);
                            if !summary.is_empty() {
                                cx.write_to_clipboard(ClipboardItem::new_string(
                                    summary.to_owned(),
                                ));
                                view.system.copied = true;
                                cx.notify();
                            }
                        })),
                    ),
            )
            .when(self.system.copied, |body| {
                body.child(div().text_color(rgb(p.muted)).child("诊断报告已复制"))
            })
            .when(!self.system.file_report.is_empty(), |body| {
                body.child(
                    div()
                        .p_2()
                        .bg(rgb(p.subtle))
                        .child(self.system.file_report.clone()),
                )
            })
            .child(
                line()
                    .justify_between()
                    .flex_wrap()
                    .gap_1()
                    .pt_2()
                    .border_t_1()
                    .border_color(rgb(p.border_subtle))
                    .child(
                        div()
                            .text_size(px(11.5))
                            .text_color(rgb(p.muted))
                            .child(format!("v{}", text(&self.boot["version"]))),
                    )
                    .when(self.system.release.is_null() && !self.system.installing, |bar| {
                        bar.child(
                            quiet("updates-check", "检查更新", p, false)
                                .h(px(26.))
                                .on_click(cx.listener(|view, _, window, cx| {
                                    view.check_updates(window, cx);
                                })),
                        )
                    })
                    .when(!self.system.release.is_null() && !self.system.installing, |bar| {
                        bar.child(
                            line()
                                .gap_1()
                                .when(!installed, |btns| {
                                    btns.child(
                                        button("updates-page", "打开发布页", p, true, false)
                                            .h(px(26.))
                                            .on_click(cx.listener(|view, _, _, cx| {
                                                if let Err(err) = updater::open_releases() {
                                                    view.system.version_status = err;
                                                    cx.notify();
                                                }
                                            })),
                                    )
                                })
                                .when(installed, |btns| {
                                    btns.child(
                                        button("updates-install", "查看新版本", p, true, false)
                                            .h(px(26.))
                                            .on_click(cx.listener(|view, _, window, cx| {
                                                view.confirm_install(window, cx)
                                            })),
                                    )
                                }),
                        )
                    })
                    .when(self.system.installing, |bar| {
                        bar.child(
                            quiet("updates-cancel", "取消下载", p, false)
                                .h(px(26.))
                                .on_click(cx.listener(|view, _, _, _| {
                                    if let Some(cancel) = &view.system.cancel_install {
                                        cancel.store(true, Ordering::Release);
                                    }
                                })),
                        )
                    }),
            )
            .when(!self.system.version_status.is_empty(), |body| {
                body.child(
                    div()
                        .text_size(px(11.5))
                        .text_color(rgb(p.muted))
                        .child(self.system.version_status.clone()),
                )
            });
        let run_count = rows(&self.tasks).iter().filter(|task| active(task)).count();
        let mut tabs = line()
            .p_1()
            .gap(px(3.))
            .bg(rgb(p.subtle))
            .border_b_1()
            .border_color(rgb(p.border));
        for (tab, label) in [
            (
                SystemTab::Tasks,
                if run_count == 0 {
                    "任务".to_owned()
                } else {
                    format!("任务 ({run_count})")
                },
            ),
            (SystemTab::Account, "清能账号".to_owned()),
            (SystemTab::Diagnostics, "诊断".to_owned()),
        ] {
            tabs = tabs.child(
                quiet(SharedString::from(label.clone()), label, p, false)
                    .flex_1()
                    .h(px(28.))
                    .px_1()
                    .role(Role::Tab)
                    .aria_selected(self.system.tab == tab)
                    .when(self.system.tab == tab, |tab| {
                        tab.bg(rgb(p.surface)).font_weight(FontWeight::SEMIBOLD)
                    })
                    .on_click(cx.listener(move |view, _, window, cx| {
                        if view.system.tab == SystemTab::Account && tab != SystemTab::Account {
                            view.schedule_account(Duration::from_millis(500), true, window, cx);
                        }
                        view.system.tab = tab;
                        view.open_system(window, cx);
                        cx.notify();
                    })),
            );
        }
        let content = match self.system.tab {
            SystemTab::Tasks => self.task_list(p, cx),
            SystemTab::Account => account,
            SystemTab::Diagnostics => diagnostics,
        };
        div()
            .absolute()
            .left(px(10.))
            .bottom(px(44.))
            .child(deferred(
                anchored()
                    .anchor(Anchor::BottomLeft)
                    .snap_to_window_with_margin(px(8.))
                    .child(
                        column()
                            .id("system-status")
                            .role(Role::Dialog)
                            .aria_label("系统状态与设置")
                            .w(px(312.))
                            .rounded(px(8.))
                            .border_1()
                            .border_color(rgb(p.border))
                            .bg(rgb(p.surface))
                            .shadow_lg()
                            .occlude()
                            .overflow_hidden()
                            .on_mouse_down_out(cx.listener(|view, _, window, cx| {
                                view.status = false;
                                view.schedule_account(Duration::from_millis(500), true, window, cx);
                                cx.notify();
                            }))
                            .child(tabs)
                            .child(
                                column()
                                    .id("system-content")
                                    .p_3()
                                    .max_h(px(360.))
                                    .overflow_y_scroll()
                                    .child(content),
                            ),
                    ),
            ))
    }

    pub(crate) fn check_updates(&mut self, window: &Window, cx: &Context<Self>) {
        self.system.version_status = "正在检查更新…".into();
        self.call(
            "updates.check",
            json!({}),
            window,
            cx,
            |view, result, window, cx| match result {
                Ok(_) => view.poll_updates(window, cx),
                Err(error) => view.system.version_status = error,
            },
        );
    }

    fn poll_updates(&self, window: &Window, cx: &Context<Self>) {
        self.call(
            "updates.status",
            json!({}),
            window,
            cx,
            |view, result, window, cx| match result {
                Ok(state) if state["checking"] == true => {
                    cx.spawn_in(window, async move |view, cx| {
                        cx.background_executor()
                            .timer(Duration::from_millis(350))
                            .await;
                        let _ =
                            view.update_in(cx, |view, window, cx| view.poll_updates(window, cx));
                    })
                    .detach();
                }
                Ok(state) => {
                    view.system.release = state["release"].clone();
                    view.system.version_status = if let Some(error) = state["error"].as_str() {
                        error.into()
                    } else if state["release"].is_null() {
                        "当前已是最新版本".into()
                    } else {
                        format!("发现新版本 v{}", text(&state["release"]["version"]))
                    };
                }
                Err(error) => view.system.version_status = error,
            },
        );
    }

    fn update_blocked(&self, cx: &App) -> bool {
        self.system.installing
            || self.submitting
            || rows(&self.tasks).iter().any(active)
            || self.wps.saving
            || self.wps_dirty(cx)
            || self.editor.is_some()
            || self.topology_open
    }

    fn confirm_install(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.update_blocked(cx) {
            self.system.version_status = "请先结束当前任务或关闭编辑器。".into();
            cx.notify();
            return;
        }
        let version = text(&self.system.release["version"]).to_owned();
        if version.is_empty() {
            return;
        }
        let ask = window.prompt(
            PromptLevel::Warning,
            "开始更新",
            Some(&format!(
                "将下载、校验并安装 v{version}。安装时工具箱会自动退出并重启。"
            )),
            &["开始更新", "取消"],
            cx,
        );
        cx.spawn_in(window, async move |view, cx| {
            if ask.await != Ok(0) {
                return;
            }
            let Some((paths, backend, cancel)) = view
                .update_in(cx, |view, _, cx| {
                    if view.update_blocked(cx) {
                        view.system.version_status = "请先结束当前任务或关闭编辑器。".into();
                        cx.notify();
                        return None;
                    }
                    let cancel = Arc::new(AtomicBool::new(false));
                    view.system.installing = true;
                    view.system.cancel_install = Some(cancel.clone());
                    view.system.version_status = "正在准备下载…".into();
                    cx.notify();
                    Some((view.paths.clone(), view.backend.clone(), cancel))
                })
                .ok()
                .flatten()
            else {
                return;
            };
            let (progress_tx, progress_rx) = mpsc::channel::<String>();
            let install_task = cx.background_spawn(async move {
                let _ = backend.request("ui.credentials.cancel", json!({}));
                updater::install(&paths, &version, &backend, cancel, progress_tx)
            });
            // Poll progress messages until the install finishes.
            let (done_tx, done_rx) = async_channel::bounded(1);
            cx.background_spawn(async move {
                let res = install_task.await;
                let _ = done_tx.send(res).await;
            })
            .detach();
            loop {
                while let Ok(msg) = progress_rx.try_recv() {
                    let _ = view.update_in(cx, |view, _, cx| {
                        view.system.version_status = msg;
                        cx.notify();
                    });
                }
                if let Ok(outcome) = done_rx.try_recv() {
                    let _ = view.update_in(cx, |view, window, cx| {
                        view.system.installing = false;
                        view.system.cancel_install = None;
                        match outcome {
                            Ok(true) => view.shutdown(window, cx),
                            Ok(false) => view.system.version_status = "已取消更新。".into(),
                            Err(error) => view.system.version_status = error,
                        }
                        cx.notify();
                    });
                    break;
                }
                cx.background_executor()
                    .timer(Duration::from_millis(120))
                    .await;
            }
        })
        .detach();
    }
}
