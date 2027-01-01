//! Electricity Toolbox Windows GPUI Desktop Client (synced 1:1 with macOS `gpui-pilot`).
#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod dates;
mod forms;
mod logs;
mod market;
mod paths;
mod platform;
mod power_adjust;
mod redaction;
mod rpc;
mod system;
mod theme;
mod updater;
mod view;
mod wps;

use forms::ToolForms;
use gpui_kit::{
    component::input::{InputEvent, InputState},
    prelude::*,
    *,
};
use market::MarketEditor;
use paths::ToolPaths;
use platform::SingleInstanceGuard;
use rpc::{service_command, Backend, Notice, DISCONNECTED_MESSAGE};
use serde_json::{json, Value};
use std::{collections::HashMap, path::PathBuf, sync::Arc};
use system::{Panel, SettingsTab, SystemPanel};
use theme::{sync_theme, DEFAULT_WINDOW_H, DEFAULT_WINDOW_W, MIN_WINDOW_H, MIN_WINDOW_W};
use wps::Wps;

const ONLINE: &str = "online-energy";
const REPORT: &str = "market-report";
const SOURCES: [(&str, &str, i64); 3] = [
    ("day_report", "D 日收益表", 0),
    ("previous_report", "D-1 日收益表", -1),
    ("d2_report", "D-2 日收益表", -2),
];
const TOOL_IDS: [&str; 17] = [
    "daily-pdf-parser",
    "group-upload",
    "guangdong-price",
    "market-report",
    "market-table",
    "online-energy",
    "power-adjust",
    "power-benefit",
    "private-batch-upload",
    "report",
    "section-analysis",
    "spot-price",
    "summary-upload",
    "trade-analysis",
    "transaction-info",
    "wind-forecast",
    "wps-writer",
];

fn text(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

fn rows(value: &Value) -> &[Value] {
    value.as_array().map(Vec::as_slice).unwrap_or_default()
}

fn active(task: &Value) -> bool {
    matches!(
        text(&task["state"]),
        "created" | "queued" | "running" | "cancelling"
    )
}

struct Pilot {
    paths: ToolPaths,
    backend: Arc<Backend>,
    forms: ToolForms,
    system: SystemPanel,
    wps: Wps,
    power_adjust: power_adjust::PowerAdjustState,
    request: HashMap<String, (Value, String)>,
    date_picker: Option<dates::DatePicker>,
    date_errors: HashMap<EntityId, String>,
    date_linked: bool,
    forecast_predict: bool,
    tool_settings: bool,
    boot: Value,
    tasks: Value,
    dates: [Entity<InputState>; 2],
    search: Entity<InputState>,
    command_first: FocusHandle,
    _subscriptions: Vec<Subscription>,
    report: Value,
    current: String,
    logs: HashMap<String, Vec<logs::LogEntry>>,
    cursor: u64,
    refreshing: bool,
    refresh_again: bool,
    ready: bool,
    error: String,
    report_date: String,
    manual: Value,
    market_preview_ready: bool,
    editor: Option<MarketEditor>,
    commands: bool,
    notes: bool,
    logs_open: bool,
    log_mode: logs::LogViewMode,
    log_follow: bool,
    log_notice: String,
    wind_preview: Option<PathBuf>,
    log_search: Entity<InputState>,
    log_scroll: ScrollHandle,
    record_log_mode: logs::LogViewMode,
    record_log_search: Entity<InputState>,
    record_log_notice: String,
    record_log_scroll: ScrollHandle,
    record_log_loading: Option<String>,
    submitting: bool,
    closing: bool,
    topology_open: bool,
    close_prompt: bool,
}

struct StartupData {
    boot: Value,
    tasks: Value,
    wps: Value,
    events: Value,
}

fn load_startup_data(service: &Arc<Backend>) -> Result<StartupData, String> {
    let boot = service.request("ui.bootstrap", json!({}))?;
    let tasks = service.request("tasks", json!({}))?;
    let wps = service.request("wps.get", json!({}))?;
    let events = service.request("events", json!({"after": 0}))?;
    Ok(StartupData {
        boot,
        tasks,
        wps,
        events,
    })
}

fn shutdown_backend_best_effort(backend: &Arc<Backend>) {
    let _ = backend.request("shutdown", json!({"cancel": true}));
    if backend
        .wait_for_exit(std::time::Duration::from_secs(3))
        .is_err()
    {
        let _ = backend.kill();
        let _ = backend.wait_for_exit(std::time::Duration::from_secs(2));
    }
}

impl Pilot {
    fn new(
        paths: ToolPaths,
        backend: Arc<Backend>,
        startup: StartupData,
        notices: async_channel::Receiver<Notice>,
        ready_event: Option<std::ffi::OsString>,
        startup_begin: std::time::Instant,
        initial_page: Option<String>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        sync_theme(window, cx);
        let dates = std::array::from_fn(|_| {
            cx.new(|cx| InputState::new(window, cx).placeholder("YYYY-MM-DD"))
        });
        let search = cx.new(|cx| InputState::new(window, cx).placeholder("查找工具或操作…"));
        let log_search = cx.new(|cx| InputState::new(window, cx).placeholder("查找日志…"));
        let record_log_search = cx.new(|cx| InputState::new(window, cx).placeholder("查找日志…"));
        let mut subscriptions = vec![
            cx.subscribe(&search, |_, _, event: &InputEvent, cx| {
                if matches!(event, InputEvent::Change) {
                    cx.notify();
                }
            }),
            cx.subscribe(&log_search, |_, _, event: &InputEvent, cx| {
                if matches!(event, InputEvent::Change) {
                    cx.notify();
                }
            }),
            cx.subscribe(&record_log_search, |_, _, event: &InputEvent, cx| {
                if matches!(event, InputEvent::Change) {
                    cx.notify();
                }
            }),
            window.observe_window_appearance(|window, cx| {
                sync_theme(window, cx);
                window.refresh();
            }),
        ];
        subscriptions.extend(dates.iter().map(|input| Self::bind_date(input, window, cx)));

        let entity = cx.weak_entity();
        window.on_window_should_close(cx, move |window, cx| {
            let _ = entity.update(cx, |view, cx| view.close(window, cx));
            false
        });
        let entity = cx.weak_entity();
        subscriptions.push(cx.intercept_keystrokes(move |event, window, app| {
            let handled = entity
                .update(app, |view, cx| view.key(event, window, cx))
                .unwrap_or(false);
            if handled {
                app.stop_propagation();
            }
        }));

        let StartupData {
            boot,
            tasks,
            wps: wps_config,
            events,
        } = startup;
        if let Some(tool) = rows(&boot["catalog"])
            .iter()
            .find(|tool| tool["id"] == ONLINE)
        {
            for (input, key) in dates.iter().zip(["start_date", "end_date"]) {
                if let Some(field) = rows(&tool["fields"])
                    .iter()
                    .find(|field| field["key"] == key)
                {
                    input.update(cx, |input, cx| {
                        input.set_value(text(&field["default"]), window, cx)
                    });
                }
            }
        }
        let report = boot["initial"][REPORT].clone();
        let forms = ToolForms::load(&boot, window, cx);
        let mut wps = Wps::default();
        wps.config = wps_config;

        cx.spawn_in(window, async move |view, cx| {
            while let Ok(notice) = notices.recv().await {
                let _ = view.update_in(cx, |view, window, cx| match notice {
                    Notice::Event(event)
                        if matches!(text(&event["kind"]), "tasks-changed" | "task-finished") =>
                    {
                        view.refresh(window, cx)
                    }
                    Notice::Disconnected if !view.closing => {
                        view.error = DISCONNECTED_MESSAGE.into();
                        cx.notify();
                    }
                    _ => {}
                });
            }
        })
        .detach();

        let mut pilot = Self {
            paths,
            backend,
            forms,
            system: SystemPanel::new(window, cx),
            wps,
            power_adjust: power_adjust::PowerAdjustState::new(window, cx),
            request: HashMap::new(),
            date_picker: None,
            date_errors: HashMap::new(),
            date_linked: true,
            forecast_predict: true,
            tool_settings: false,
            boot,
            tasks: Value::Null,
            dates,
            search,
            command_first: cx.focus_handle(),
            _subscriptions: subscriptions,
            report,
            current: ONLINE.into(),
            logs: HashMap::new(),
            cursor: 0,
            refreshing: false,
            refresh_again: false,
            ready: true,
            error: String::new(),
            report_date: String::new(),
            manual: Value::Null,
            market_preview_ready: false,
            editor: None,
            commands: false,
            notes: false,
            logs_open: false,
            log_mode: logs::LogViewMode::Friendly,
            log_follow: true,
            log_notice: String::new(),
            wind_preview: None,
            log_search,
            log_scroll: ScrollHandle::default(),
            record_log_mode: logs::LogViewMode::Friendly,
            record_log_search,
            record_log_notice: String::new(),
            record_log_scroll: ScrollHandle::default(),
            record_log_loading: None,
            submitting: false,
            closing: false,
            topology_open: false,
            close_prompt: false,
        };
        pilot.apply_events(tasks, events);
        pilot.check_updates_silent(window, cx);
        pilot.start_retention_timer(window, cx);
        let target_page = initial_page
            .as_deref()
            .filter(|page| {
                *page == "task-center"
                    || rows(&pilot.boot["catalog"])
                        .iter()
                        .any(|tool| tool["id"] == *page)
            })
            .or_else(|| {
                let last = text(&pilot.boot["last_tool"]);
                rows(&pilot.boot["catalog"])
                    .iter()
                    .any(|tool| tool["id"] == last)
                    .then_some(last)
            })
            .map(str::to_owned);
        if target_page.as_deref() == Some("task-center") {
            pilot.open_panel(Panel::History, window, cx);
        } else if let Some(page) = target_page {
            pilot.navigate(&page, window, cx);
        }
        if let Some(path) = pilot.report["day_report"]
            .as_str()
            .filter(|path| !path.is_empty())
            .map(str::to_owned)
        {
            pilot.detect_date(path, window, cx);
        }
        if let Some(event_name) = ready_event {
            let service = pilot.backend.clone();
            let boot_home = pilot.paths.app_home.clone();
            let view = cx.weak_entity();
            window.on_next_frame(move |window, _| {
                let event_name = event_name.clone();
                let service = service.clone();
                let boot_home = boot_home.clone();
                let view = view.clone();
                window.on_next_frame(move |window, cx| {
                    window
                        .spawn(cx, async move |cx| {
                            let ping_service = service.clone();
                            let ping_ok = cx
                                .background_spawn(async move { ping_service.ping().is_ok() })
                                .await;
                            if !ping_ok {
                                platform::record_startup_error(
                                    Some(&boot_home),
                                    "gpui-ready",
                                    "业务后台 ping 健康检查未通过",
                                );
                                cx.background_spawn(async move {
                                    shutdown_backend_best_effort(&service);
                                })
                                .await;
                                std::process::exit(1);
                            }
                            for _ in 0..25 {
                                let visible = cx
                                    .update(|window, _| platform::is_window_visible(window))
                                    .unwrap_or(false);
                                if visible {
                                    platform::clear_startup_error(&boot_home);
                                    platform::signal_update_ready(&event_name);
                                    platform::record_startup_info(
                                        Some(&boot_home),
                                        "gpui-ready",
                                        &format!(
                                            "主窗口已可见并触发更新就绪事件（total={}ms）",
                                            startup_begin.elapsed().as_millis()
                                        ),
                                    );
                                    let _ = view.update_in(cx, |view, window, cx| {
                                        view.check_update_recovery(window, cx);
                                    });
                                    return;
                                }
                                cx.background_executor()
                                    .timer(std::time::Duration::from_millis(80))
                                    .await;
                            }
                            platform::record_startup_error(
                                Some(&boot_home),
                                "gpui-ready",
                                "主窗口在 2 秒内未进入可见状态",
                            );
                            cx.background_spawn(async move {
                                shutdown_backend_best_effort(&service);
                            })
                            .await;
                            std::process::exit(1);
                        })
                        .detach();
                });
            });
        } else {
            pilot.check_update_recovery(window, cx);
        }
        pilot
    }

    fn check_update_recovery(&self, window: &Window, cx: &Context<Self>) {
        let boot_paths = self.paths.clone();
        cx.spawn_in(window, async move |view, cx| {
            let recovery = cx
                .background_spawn(async move { updater::recovery_message(&boot_paths) })
                .await;
            if let Some(message) = recovery {
                let _ = view.update_in(cx, |view, window, cx| {
                    view.system.version_status = message.clone();
                    view.system.update_error = true;
                    let notice = window.prompt(
                        PromptLevel::Warning,
                        "上次更新未完成",
                        Some(&message),
                        &["知道了"],
                        cx,
                    );
                    cx.spawn_in(window, async move |_, _| {
                        let _ = notice.await;
                    })
                    .detach();
                    cx.notify();
                });
            }
        })
        .detach();
    }

    fn call(
        &self,
        method: &'static str,
        params: Value,
        window: &Window,
        cx: &Context<Self>,
        done: impl FnOnce(&mut Self, Result<Value, String>, &mut Window, &mut Context<Self>) + 'static,
    ) {
        let backend = self.backend.clone();
        cx.spawn_in(window, async move |view, cx| {
            let result = cx
                .background_spawn(async move { backend.request(method, params) })
                .await;
            let _ = view.update_in(cx, |view, window, cx| {
                done(view, result, window, cx);
                cx.notify();
            });
        })
        .detach();
    }

    fn scroll_log_to_bottom(&self, window: &mut Window) {
        let scroll = self.log_scroll.clone();
        window.on_next_frame(move |window, _| {
            window.on_next_frame(move |window, _| {
                scroll.scroll_to_bottom();
                window.refresh();
            });
        });
    }

    fn apply_events(&mut self, tasks: Value, events: Value) -> bool {
        if self.logs_open {
            let max_y = self.log_scroll.max_offset().y;
            let cur_y = -self.log_scroll.offset().y;
            if max_y > px(0.) && max_y - cur_y > px(32.) {
                self.log_follow = false;
            } else if max_y <= px(0.) || max_y - cur_y <= px(24.) {
                self.log_follow = true;
            }
        }
        self.tasks = tasks;
        self.cursor = events["cursor"].as_u64().unwrap_or(self.cursor);
        let current_task_id = self.recent().map(|task| text(&task["id"]).to_owned());
        let mut received_for_current = false;
        for event in rows(&events["events"]) {
            if event["kind"] == "log" {
                let tid = text(&event["task_id"]);
                let time = logs::format_time_hms(text(&event["created_at"]));
                self.logs
                    .entry(tid.into())
                    .or_default()
                    .push(logs::LogEntry::new(time, text(&event["message"])));
                if current_task_id.as_deref() == Some(tid) {
                    received_for_current = true;
                }
            }
        }
        received_for_current
    }

    fn refresh(&mut self, window: &Window, cx: &Context<Self>) {
        if self.refreshing {
            self.refresh_again = true;
            return;
        }
        self.refreshing = true;
        let after = self.cursor;
        let backend = self.backend.clone();
        cx.spawn_in(window, async move |view, cx| {
            let updated = cx
                .background_spawn(async move {
                    let tasks = backend.request("tasks", json!({}))?;
                    let events = backend.request("events", json!({"after": after}))?;
                    Ok::<_, String>((tasks, events))
                })
                .await;
            let _ = view.update_in(cx, |view, window, cx| {
                view.refreshing = false;
                match updated {
                    Ok((tasks, events)) => {
                        view.refresh_history_if_finished(&tasks, window, cx);
                        let received = view.apply_events(tasks, events);
                        if received && view.logs_open && view.log_follow {
                            view.scroll_log_to_bottom(window);
                        }
                        view.observe_wps(window, cx);
                        view.observe_power_adjust(window, cx);
                    }
                    Err(error) if !view.closing => view.error = error,
                    _ => {}
                }
                if std::mem::take(&mut view.refresh_again) {
                    view.refresh(window, cx);
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn navigate(&mut self, tool: &str, window: &mut Window, cx: &mut Context<Self>) {
        if self.in_center() {
            self.close_panel(window, cx);
        }
        if self.wps_dirty(cx) && tool != self.current {
            self.leave_wps_for(wps::WpsExit::Tool(tool.to_owned()), window, cx);
            return;
        }
        self.current = tool.into();
        self.date_picker = None;
        self.tool_settings = false;
        self.close_wps_panel();
        self.error.clear();
        self.logs_open = false;
        self.log_notice.clear();
        self.log_search
            .update(cx, |input, cx| input.set_value("", window, cx));
        self.commands = false;
        if tool == "wps-writer" {
            self.open_wps_workspace(window, cx);
            self.load_wps_recovery(window, cx);
        } else if tool == "power-adjust" {
            self.open_power_adjust(window, cx);
        }
        cx.notify();
    }

    fn task_for(&self, tool: &str) -> Option<&Value> {
        let mut tasks = rows(&self.tasks)
            .iter()
            .rev()
            .filter(|task| task["tool_id"] == tool);
        let latest = tasks.next()?;
        if active(latest) {
            Some(latest)
        } else {
            tasks.find(|task| active(task)).or(Some(latest))
        }
    }

    fn recent(&self) -> Option<&Value> {
        self.task_for(&self.current)
    }

    fn busy(&self) -> bool {
        self.submitting || self.system.installing || self.recent().is_some_and(active)
    }

    fn submit(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.current == "wps-writer" {
            self.submit_wps(window, cx);
        } else if self.current == "power-adjust" {
            // Each power-adjust tab exposes explicit primary actions in the page and dock.
        } else {
            let action = self.main_action().to_owned();
            self.start_action(&action, window, cx);
        }
    }

    fn start_action(&mut self, action: &str, window: &mut Window, cx: &mut Context<Self>) {
        if self.current == "wps-writer"
            && matches!(action, "run" | "preview")
            && !self.wps_can_run(action, cx)
        {
            return;
        }
        let mut values = self.values(cx);
        if self.current == "summary-upload" && action == "run" && values["mode"] != "summary" {
            let Some(preview) = self.summary_preview(&values) else {
                self.error = "请先预览上传文件并核对目标。".into();
                cx.notify();
                return;
            };
            for key in ["review_fingerprint", "output_file", "output_review"] {
                values[key] = preview[key].clone();
            }
        }
        if self.current == "group-upload"
            && action == "run"
            && text(&self.forms.value("group-upload", "_selection", cx)).is_empty()
        {
            self.error = "请添加可识别的能销文件。".into();
            cx.notify();
            return;
        }
        if self.current == "daily-pdf-parser"
            && values["mode"] == "upload"
            && action == "run"
            && text(&values["output_path"]).is_empty()
        {
            self.error = "请选择已有报价容量 Excel。".into();
            cx.notify();
            return;
        }
        self.prepare_action(
            self.current.clone(),
            action.to_owned(),
            values,
            String::new(),
            window,
            cx,
        );
    }

    fn prepare_action(
        &mut self,
        tool: String,
        action: String,
        values: Value,
        gate: String,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if !self.ready
            || self.busy()
            || self.closing
            || self.backend.is_disconnected()
            || self.system.installing
        {
            return;
        }
        self.error.clear();
        self.submitting = true;
        let service = self.backend.clone();
        let params =
            json!({"tool_id": tool, "action": action, "values": values, "field_feedback": true});
        cx.spawn_in(window, async move |view, cx| {
            let prepared = cx
                .background_spawn(async move {
                    let prepared = service.request("prepare_task", params.clone())?;
                    if let Some(message) = prepared["field_error"]["message"].as_str() {
                        return Err(message.to_owned());
                    }
                    if params["tool_id"] == "wps-writer"
                        && matches!(text(&params["action"]), "run" | "preview")
                    {
                        let status = service.request(
                            "ui.wps.login_status",
                            json!({"config": prepared["values"]["config"]}),
                        )?;
                        if status["state"] != "logged_in" {
                            return Err(status["message"]
                                .as_str()
                                .unwrap_or("请先登录 WPS。")
                                .to_owned());
                        }
                    }
                    let missing = service.request("ui.requires_credentials", params)? == true
                        && service.request("credentials.get", json!({}))?["configured"] != true;
                    Ok::<_, String>((prepared, missing))
                })
                .await;
            let _ = view.update_in(cx, |view, window, cx| {
                match prepared {
                    Ok((_, true)) => {
                        view.submitting = false;
                        view.error = "请先填写并保存清能网站账号。".into();
                        view.open_panel(Panel::Settings(SettingsTab::Account), window, cx);
                    }
                    Ok((prepared, false)) => {
                        let confirmation = [gate.as_str(), text(&prepared["confirmation"])]
                            .into_iter()
                            .filter(|value| !value.is_empty())
                            .collect::<Vec<_>>()
                            .join("\n\n");
                        if confirmation.is_empty() {
                            view.launch_task(tool, action, prepared["values"].clone(), window, cx);
                        } else {
                            let prompt = window.prompt(
                                PromptLevel::Warning,
                                "确认操作",
                                Some(&confirmation),
                                &["继续", "取消"],
                                cx,
                            );
                            cx.spawn_in(window, async move |view, cx| {
                                let confirmed = prompt.await == Ok(0);
                                let _ = view.update_in(cx, |view, window, cx| {
                                    if confirmed && !view.closing {
                                        view.launch_task(
                                            tool,
                                            action,
                                            prepared["values"].clone(),
                                            window,
                                            cx,
                                        );
                                    } else {
                                        view.submitting = false;
                                        cx.notify();
                                    }
                                });
                            })
                            .detach();
                        }
                    }
                    Err(error) => {
                        view.submitting = false;
                        view.error = error;
                    }
                }
                cx.notify();
            });
        })
        .detach();
        cx.notify();
    }

    fn launch_task(
        &mut self,
        tool: String,
        action: String,
        values: Value,
        window: &Window,
        cx: &Context<Self>,
    ) {
        let signature = json!([action, values]);
        let entry = self
            .request
            .entry(tool.clone())
            .or_insert_with(|| (Value::Null, String::new()));
        if entry.0 != signature {
            *entry = (signature, uuid::Uuid::new_v4().to_string());
        }
        let request_id = entry.1.clone();
        self.call(
            "start",
            json!({
                "tool_id": tool,
                "action": action,
                "values": values,
                "request_id": request_id,
                "confirmed": true
            }),
            window,
            cx,
            move |view, result, window, cx| match result {
                Ok(id) => {
                    view.request.remove(&tool);
                    view.refresh(window, cx);
                    view.wait_for_started_task(text(&id).to_owned(), window, cx);
                }
                Err(error) => {
                    view.submitting = false;
                    view.error = error;
                }
            },
        );
    }

    fn wait_for_started_task(&self, id: String, window: &Window, cx: &Context<Self>) {
        self.call(
            "tasks",
            json!({}),
            window,
            cx,
            move |view, result, window, cx| {
                view.submitting = false;
                match result {
                    Ok(tasks) if rows(&tasks).iter().any(|task| task["id"] == id) => {
                        view.refresh_history_if_finished(&tasks, window, cx);
                        view.tasks = tasks;
                        view.refresh(window, cx);
                    }
                    Ok(_) => view.error = "后台未返回新任务，请刷新任务状态。".into(),
                    Err(error) => view.error = error,
                }
            },
        );
    }

    fn retry_task(&self, id: String, window: &Window, cx: &Context<Self>) {
        self.call(
            "task.retry",
            json!({"task_id": id}),
            window,
            cx,
            |view, result, window, cx| match result {
                Ok(task) if task["tool_id"] == view.current => view.prepare_action(
                    text(&task["tool_id"]).into(),
                    text(&task["action"]).into(),
                    task["values"].clone(),
                    "请核对原任务参数。重试会重新执行原来的操作。".into(),
                    window,
                    cx,
                ),
                Ok(_) => (),
                Err(error) => view.error = error,
            },
        );
    }

    fn detect_date(&self, path: String, window: &Window, cx: &mut Context<Self>) {
        self.call(
            "ui.market.report_date",
            json!({"path": path}),
            window,
            cx,
            move |view, result, _, _| {
                if view.report["day_report"] != path {
                    return;
                }
                match result {
                    Ok(date) => {
                        let date = text(&date);
                        if !view.manual.is_null() && view.manual["report_date"] != date {
                            view.manual = Value::Null;
                            view.market_preview_ready = false;
                        } else if view.manual.is_null() {
                            view.market_preview_ready = false;
                        }
                        view.report_date = date.into();
                    }
                    Err(error) => {
                        view.manual = Value::Null;
                        view.market_preview_ready = false;
                        view.error = error;
                    }
                }
            },
        );
    }

    fn set_file(
        &mut self,
        key: &'static str,
        path: Option<PathBuf>,
        window: &Window,
        cx: &mut Context<Self>,
    ) {
        if self.busy() {
            return;
        }
        if path.as_ref().is_some_and(|path| {
            !path
                .extension()
                .is_some_and(|ext| ext.eq_ignore_ascii_case("xlsx"))
        }) {
            self.error = "请选择 .xlsx 收益表。".into();
            cx.notify();
            return;
        }
        let value = path
            .map(|path| path.to_string_lossy().into_owned())
            .unwrap_or_default();
        self.report[key] = json!(value);
        self.error.clear();
        self.call(
            "ui.dialog.remember",
            json!({"key": format!("{REPORT}.{key}"), "path": value}),
            window,
            cx,
            |view, result, _, _| {
                if let Err(error) = result {
                    view.error = error;
                }
            },
        );
        if key == "day_report" {
            self.report_date.clear();
            if value.is_empty() {
                self.manual = Value::Null;
                self.market_preview_ready = false;
            } else {
                self.detect_date(value, window, cx);
            }
        }
        cx.notify();
    }

    fn select_file(&self, key: &'static str, window: &Window, cx: &mut Context<Self>) {
        let picked = platform::pick_file(window, "选择收益表", None, &["xlsx"]);
        cx.spawn_in(window, async move |view, cx| {
            if let Some(path) = picked.await {
                let _ = view.update_in(cx, |view, window, cx| {
                    view.set_file(key, Some(path), window, cx)
                });
            }
        })
        .detach();
    }

    fn open_path(&mut self, path: &str) {
        if let Err(error) = platform::open_path_or_url(path) {
            self.error = error;
        }
    }

    fn output_dir(&self, window: &Window, cx: &Context<Self>) {
        self.call(
            "ui.output.directory",
            json!({"tool_id": self.current, "values": self.values(cx)}),
            window,
            cx,
            |view, result, _, _| match result {
                Ok(path) => view.open_path(text(&path)),
                Err(error) => view.error = error,
            },
        );
    }

    pub(crate) fn exit_for_update(&mut self, window: &Window, cx: &mut Context<Self>) {
        if self.closing {
            return;
        }
        self.closing = true;
        let service = self.backend.clone();
        cx.spawn_in(window, async move |view, cx| {
            cx.background_spawn(async move {
                let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
                while !service.is_disconnected() && std::time::Instant::now() < deadline {
                    if matches!(service.try_wait(), Ok(Some(_))) {
                        break;
                    }
                    std::thread::sleep(std::time::Duration::from_millis(50));
                }
            })
            .await;
            let _ = view.update_in(cx, |_, window, cx| {
                window.remove_window();
                cx.quit();
            });
        })
        .detach();
    }

    fn shutdown(&mut self, window: &Window, cx: &mut Context<Self>) {
        if self.closing || self.flush_account_before_shutdown(window, cx) {
            return;
        }
        self.closing = true;
        let service = self.backend.clone();
        let last_tool = self.current.clone();
        cx.spawn_in(window, async move |view, cx| {
            let outcome: Result<(), String> = cx
                .background_spawn(async move {
                    if !service.is_disconnected() {
                        if let Err(error) =
                            service.request("ui.navigation.save", json!({"tool_id": last_tool}))
                        {
                            eprintln!("无法保存上次使用的工具：{}", crate::redaction::redact(&error));
                        }
                    }
                    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(15);
                    while !service.is_disconnected() {
                        match service.request("shutdown", json!({"cancel": true})) {
                            Ok(_) => break,
                            Err(_) if service.is_disconnected() => break,
                            Err(err) if err == "后台任务尚未退出，请稍后重试"
                                && std::time::Instant::now() < deadline =>
                            {
                                std::thread::sleep(std::time::Duration::from_millis(250));
                            }
                            Err(err) => return Err(err),
                        }
                    }
                    service.wait_for_exit(std::time::Duration::from_secs(5))
                        .map(|_| ())
                        .map_err(|err| err.to_string())
                })
                .await;
            let _ = view.update_in(cx, |view, window, cx| match outcome {
                Ok(()) => {
                    window.remove_window();
                    cx.quit();
                }
                Err(err) => {
                    view.closing = false;
                    view.error = err;
                    cx.notify();
                }
            });
        })
        .detach();
    }

    fn close(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.closing || self.close_prompt {
            return;
        }
        if self.system.installing {
            self.open_panel(Panel::Settings(SettingsTab::Account), window, cx);
            return;
        }
        if self.backend.is_disconnected() {
            self.shutdown(window, cx);
            return;
        }
        if self.wps_dirty(cx) {
            self.leave_wps_for(wps::WpsExit::Close, window, cx);
            return;
        }
        if self.editor.is_some() {
            self.close_editor(window, cx);
            return;
        }
        let has_protected = self.wps.saving
            || rows(&self.tasks).iter().any(|task| {
                active(task)
                    && task["cancellable"] != true
                    && task["queue_position"].as_u64().unwrap_or(0) == 0
            });
        if has_protected {
            self.close_prompt = true;
            let notice = window.prompt(
                PromptLevel::Warning,
                "存在不可安全中断的任务",
                Some("当前有受保护的写入或上传任务正在执行，请等待完成后再退出。"),
                &["知道了"],
                cx,
            );
            cx.spawn_in(window, async move |view, cx| {
                let _ = notice.await;
                let _ = view.update_in(cx, |view, _, _| {
                    view.close_prompt = false;
                });
            })
            .detach();
            return;
        }
        if !rows(&self.tasks).iter().any(active) && !self.submitting {
            self.close_topology(window, cx);
            return;
        }
        self.close_prompt = true;
        let confirm = window.prompt(
            PromptLevel::Warning,
            "任务仍在运行",
            Some("取消任务后退出？"),
            &["继续运行", "退出"],
            cx,
        );
        cx.spawn_in(window, async move |view, cx| {
            let confirmed = confirm.await == Ok(1);
            let _ = view.update_in(cx, |view, window, cx| {
                view.close_prompt = false;
                if confirmed {
                    view.close_topology(window, cx);
                }
            });
        })
        .detach();
    }

    fn close_topology(&mut self, window: &Window, cx: &mut Context<Self>) {
        if !self.topology_open || self.backend.is_disconnected() {
            self.shutdown(window, cx);
            return;
        }
        self.close_prompt = true;
        self.call(
            "ui.section.status",
            json!({}),
            window,
            cx,
            |view, result, window, cx| match result {
                Ok(status) if status["dirty"] != true => {
                    view.close_prompt = false;
                    view.shutdown(window, cx);
                }
                Ok(_) => {
                    let prompt = window.prompt(
                        PromptLevel::Warning,
                        "拓扑名单有未应用的修改",
                        Some("退出将丢弃尚未应用的浏览器编辑。"),
                        &["继续编辑", "退出"],
                        cx,
                    );
                    cx.spawn_in(window, async move |view, cx| {
                        let confirmed = prompt.await == Ok(1);
                        let _ = view.update_in(cx, |view, window, cx| {
                            view.close_prompt = false;
                            if confirmed {
                                view.shutdown(window, cx);
                            }
                        });
                    })
                    .detach();
                }
                Err(error) => {
                    view.close_prompt = false;
                    view.error = error;
                }
            },
        );
    }

    fn key(&mut self, event: &KeystrokeEvent, window: &mut Window, cx: &mut Context<Self>) -> bool {
        let key = &event.keystroke;
        let ctrl = key.modifiers.control || key.modifiers.platform;
        if ctrl && key.key == "q" {
            self.close(window, cx);
            return true;
        }
        if self.editor.is_some() {
            return self.market_key(event, window, cx);
        }
        if self.system.record.is_some() {
            if key.key == "escape" {
                self.system.record = None;
                self.record_log_loading = None;
                cx.notify();
                return true;
            }
            return false;
        }
        if ctrl && key.key == "s" && self.current == "wps-writer" && !self.in_center() {
            self.validate_wps(window, cx);
            return true;
        }
        if ctrl
            && key.key == "enter"
            && self.ready
            && self.system.panel.is_none()
            && !self.commands
            && !self.notes
            && !self.wps_dirty(cx)
        {
            self.submit(window, cx);
            return true;
        }
        if !ctrl && self.command_key(&key.key, window, cx) {
            return true;
        }
        if ctrl && key.key == "." && self.ready {
            if matches!(self.system.panel, Some(Panel::Settings(_))) {
                self.close_panel(window, cx);
            } else {
                self.open_panel(Panel::Settings(SettingsTab::Account), window, cx);
            }
            return true;
        }
        if ctrl && key.key == "k" && self.ready {
            self.open_commands(window, cx);
            return true;
        }
        if self.system.panel.is_none()
            && !self.commands
            && !self.notes
            && self.date_key(&key.key, window, cx)
        {
            return true;
        }
        if key.key == "escape" && self.wind_preview.take().is_some() {
            cx.notify();
            return true;
        }
        if key.key == "escape" && self.close_wps_panel() {
            cx.notify();
            return true;
        }
        if key.key == "escape" && self.close_power_adjust_popups() {
            cx.notify();
            return true;
        }
        if key.key == "escape" && self.tool_settings {
            self.tool_settings = false;
            cx.notify();
            return true;
        }
        if key.key == "escape" && (self.commands || self.notes || self.system.panel.is_some()) {
            self.commands = false;
            self.notes = false;
            self.close_panel(window, cx);
            return true;
        }
        false
    }
}

fn run_smoke_check(backend: &Arc<Backend>) -> Result<(), String> {
    let ping = backend.ping()?;
    let expected_engine = if std::env::var("TOOLBOX_SERVICE_BACKEND").as_deref() == Ok("python") {
        "python"
    } else {
        "rust"
    };
    if ping["engine"] != expected_engine {
        return Err("当前任务服务与指定后端不符".into());
    }
    backend.request("tasks", json!({}))?;
    let history = backend.request("tasks.history", json!({}))?;
    if !history["items"].is_array() || history.get("next").is_none() {
        return Err("任务中心历史查询协议不匹配".into());
    }
    if ping["protocol"].as_u64() != Some(3) {
        return Err(format!("服务协议版本不匹配：{ping}"));
    }
    let boot = backend.request("ui.bootstrap", json!({}))?;
    let mut ids: Vec<&str> = rows(&boot["catalog"])
        .iter()
        .filter_map(|item| item["id"].as_str())
        .collect();
    ids.sort_unstable();
    let mut expected = TOOL_IDS.to_vec();
    expected.sort_unstable();
    if ids != expected {
        return Err(format!(
            "工具目录不一致：got={ids:?}, expected={expected:?}"
        ));
    }
    Ok(())
}

fn run(
    args: &[std::ffi::OsString],
    smoke: bool,
    resolved_home: &mut Option<PathBuf>,
) -> Result<(), String> {
    let mut source = None;
    let mut isolated = false;
    let mut isolated_home = None;
    let mut initial_page = None;
    let mut iter = args.iter();
    while let Some(arg) = iter.next() {
        match arg.to_str() {
            Some("--smoke") => {}
            Some("--source") => {
                let root = iter.next().ok_or("--source 需要源码工作区绝对路径。")?;
                source = Some(PathBuf::from(root));
            }
            Some("--page") => {
                let page = iter
                    .next()
                    .and_then(|value| value.to_str())
                    .ok_or("--page 需要有效的工具 ID。")?;
                if page != "task-center" && !TOOL_IDS.contains(&page) {
                    return Err(format!(
                        "未知工具页 `{page}`，可选值：{}",
                        TOOL_IDS.join(", ")
                    ));
                }
                initial_page = Some(page.to_owned());
            }
            Some("--isolated") => isolated = true,
            Some("--isolated-home") => {
                let home = iter.next().ok_or("--isolated-home 需要绝对路径。")?;
                isolated_home = Some(PathBuf::from(home));
            }
            Some("--allow-python-service") => {}
            _ => return Err(format!("未知启动参数：{}", arg.to_string_lossy())),
        }
    }
    if isolated_home.is_some() && !isolated {
        return Err("--isolated-home 必须与 --isolated 一起使用。".into());
    }
    let paths = if let Some(source) = source {
        if isolated {
            return Err("源码模式已单独使用测试数据目录。".into());
        }
        ToolPaths::source(source)?
    } else {
        if smoke && !isolated {
            return Err("安装冒烟需要 --isolated。".into());
        }
        let exe = std::env::current_exe().map_err(|e| format!("无法定位当前程序：{e}"))?;
        let root = exe.parent().ok_or("无法定位安装目录。")?.to_path_buf();
        ToolPaths::installed(root, isolated, isolated_home)?
    };
    let title = paths.window_title();
    *resolved_home = Some(paths.app_home.clone());

    let _instance_guard = if smoke {
        None
    } else {
        match SingleInstanceGuard::acquire(paths.mutex_name()) {
            Ok(guard) => Some(guard),
            Err(true) => {
                SingleInstanceGuard::activate_existing_window(title);
                return Ok(());
            }
            Err(false) => return Err("无法建立工具箱单实例锁，请重试。".into()),
        }
    };

    let startup_begin = std::time::Instant::now();
    let prepare_begin = std::time::Instant::now();
    paths.prepare()?;
    let prepare_ms = prepare_begin.elapsed().as_millis();

    let spawn_begin = std::time::Instant::now();
    let (tx, rx) = async_channel::unbounded();
    let backend = Backend::spawn(service_command(&paths)?, move |notice| {
        let _ = tx.try_send(notice);
    })?;
    let spawn_ms = spawn_begin.elapsed().as_millis();

    if smoke {
        let result = run_smoke_check(&backend);
        let shutdown = backend
            .request("shutdown", json!({"cancel": true}))
            .map(|_| ());
        let _ = backend.wait();
        result.and(shutdown)?;
        println!("GPUI_SMOKE=OK");
        return Ok(());
    }

    let ready_event = paths.installed.as_ref().and_then(|_| {
        std::env::var_os("TOOLBOX_UPDATE_READY_EVENT").filter(|value| {
            value.to_str().is_some_and(|name| {
                name.strip_prefix(r"Local\ElectricityToolbox.UpdateReady.")
                    .is_some_and(|suffix| !suffix.is_empty())
            })
        })
    });

    let bootstrap_begin = std::time::Instant::now();
    let startup = match load_startup_data(&backend) {
        Ok(data) => data,
        Err(err) => {
            shutdown_backend_best_effort(&backend);
            return Err(err);
        }
    };
    let bootstrap_ms = bootstrap_begin.elapsed().as_millis();
    let total_ms = startup_begin.elapsed().as_millis();
    if ready_event.is_some() || total_ms >= 2_000 {
        platform::record_startup_info(
            Some(&paths.app_home),
            "gpui-startup",
            &format!(
                "开窗前初始化完成（total={total_ms}ms, prepare={prepare_ms}ms, spawn={spawn_ms}ms, bootstrap={bootstrap_ms}ms, update_relaunch={}）",
                ready_event.is_some()
            ),
        );
    }

    gpui_kit::application()
        .with_assets(gpui_kit::assets::Assets)
        .run(move |cx| {
            gpui_kit::init(cx);
            let options = WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(Bounds::centered(
                    None,
                    size(px(DEFAULT_WINDOW_W), px(DEFAULT_WINDOW_H)),
                    cx,
                ))),
                window_min_size: Some(size(px(MIN_WINDOW_W), px(MIN_WINDOW_H))),
                titlebar: Some(TitlebarOptions {
                    title: Some(title.into()),
                    appears_transparent: true,
                    traffic_light_position: None,
                }),
                ..Default::default()
            };
            let service = backend.clone();
            let app_paths = paths.clone();
            let error_home = paths.app_home.clone();
            let page = initial_page.clone();
            let result = gpui_kit::open_window(options, cx, move |window, cx| {
                cx.new(|cx| {
                    Pilot::new(
                        app_paths,
                        service,
                        startup,
                        rx,
                        ready_event,
                        startup_begin,
                        page,
                        window,
                        cx,
                    )
                })
            });
            cx.spawn(async move |cx| {
                if let Err(error) = result.await {
                    let message = format!("无法打开 GPUI 窗口：{error}");
                    platform::record_startup_error(Some(&error_home), "gpui-window", &message);
                    eprintln!("{message}");
                    cx.background_spawn(async move {
                        shutdown_backend_best_effort(&backend);
                    })
                    .await;
                    if platform::is_update_relaunch() {
                        std::process::exit(1);
                    }
                    cx.update(|cx| cx.quit());
                } else {
                    cx.update(|cx| cx.activate(true));
                }
            })
            .detach();
        });
    Ok(())
}

fn main() {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    let smoke = args.iter().any(|arg| arg == "--smoke");
    let mut resolved_home = None;
    if let Err(err) = run(&args, smoke, &mut resolved_home) {
        platform::record_startup_error(resolved_home.as_deref(), "gpui-startup", &err);
        if smoke {
            eprintln!("GPUI_SMOKE_ERR={err}");
        } else if platform::is_update_relaunch() {
            eprintln!("工具箱更新启动失败：{err}");
        } else {
            platform::show_startup_error(&err);
        }
        std::process::exit(1);
    }
}

#[cfg(test)]
mod startup_tests {
    use super::{load_startup_data, platform, shutdown_backend_best_effort, Backend};
    use std::process::Command;

    #[test]
    fn load_startup_data_fetches_all_four_bootstrap_rpcs_and_cleans_up_on_error() {
        let mut command = Command::new("powershell.exe");
        command.args([
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            r#"
            while ($line = [Console]::ReadLine()) {
                $req = $line | ConvertFrom-Json
                switch ($req.method) {
                    'ui.bootstrap' { @{id=$req.id; result=@{catalog=@(); initial=@{}}} | ConvertTo-Json -Compress }
                    'tasks'        { @{id=$req.id; result=@()} | ConvertTo-Json -Compress }
                    'wps.get'      { @{id=$req.id; result=@{configs=@()}} | ConvertTo-Json -Compress }
                    'events'       { @{id=$req.id; result=@{cursor=0; events=@()}} | ConvertTo-Json -Compress }
                    'shutdown'     { @{id=$req.id; result=$true} | ConvertTo-Json -Compress; break }
                    default        { @{id=$req.id; error='unexpected'} | ConvertTo-Json -Compress }
                }
            }
            "#,
        ]);
        platform::hide_console(&mut command);
        let backend = Backend::spawn(command, |_| {}).unwrap();
        let data = load_startup_data(&backend).unwrap();
        assert!(data.boot["catalog"].is_array());
        assert!(data.tasks.is_array());
        assert!(data.wps["configs"].is_array());
        assert_eq!(data.events["cursor"], 0);
        shutdown_backend_best_effort(&backend);
        assert!(backend.try_wait().unwrap().is_some());
    }

    #[test]
    fn load_startup_data_error_allows_clean_backend_shutdown_before_window() {
        let mut command = Command::new("powershell.exe");
        command.args([
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            r#"
            while ($line = [Console]::ReadLine()) {
                $req = $line | ConvertFrom-Json
                if ($req.method -eq 'ui.bootstrap') {
                    @{id=$req.id; error='bootstrap boom'} | ConvertTo-Json -Compress
                } elseif ($req.method -eq 'shutdown') {
                    @{id=$req.id; result=$true} | ConvertTo-Json -Compress
                    break
                }
            }
            "#,
        ]);
        platform::hide_console(&mut command);
        let backend = Backend::spawn(command, |_| {}).unwrap();
        let err = load_startup_data(&backend).err().unwrap();
        assert!(err.contains("bootstrap boom"), "{err}");
        shutdown_backend_best_effort(&backend);
        assert!(backend.try_wait().unwrap().is_some());
    }
}
