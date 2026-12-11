#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::{json, Value};
mod platform;
use std::{
    collections::{HashMap, VecDeque},
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc, Arc, Mutex,
    },
    time::Duration,
};
use tauri::{
    menu::{Menu, MenuItem},
    tray::TrayIconBuilder,
    Emitter, Manager,
};
use tauri_plugin_opener::OpenerExt;

struct Backend {
    input: Arc<Mutex<ChildStdin>>,
    child: Mutex<Child>,
    pending: Arc<Mutex<HashMap<u64, mpsc::Sender<Value>>>>,
    next_id: AtomicU64,
    disconnected: Arc<AtomicBool>,
    stderr: Arc<Mutex<VecDeque<String>>>,
}

impl Backend {
    fn launch(app: &tauri::AppHandle, ui: bool) -> Result<Arc<Self>, String> {
        let resources = app
            .path()
            .resource_dir()
            .map_err(|e| e.to_string())?
            .join("payload");
        let override_root = std::env::var_os("TOOLBOX_WORKSPACE").map(PathBuf::from);
        let use_data_home = override_root.is_none();
        let managed = !cfg!(debug_assertions) && use_data_home;
        let app_home = app_home(app)?;
        let root = if let Some(path) = override_root {
            path
        } else if cfg!(debug_assertions) {
            Path::new(env!("CARGO_MANIFEST_DIR"))
                .parent()
                .unwrap()
                .parent()
                .unwrap()
                .to_path_buf()
        } else {
            app_home.join("app")
        };
        let runtime = resources.join("runtime");
        let bundled = runtime.join(platform::bundled_python());
        let python = if bundled.is_file() {
            bundled
        } else if cfg!(debug_assertions) {
            root.join(platform::venv_python())
        } else {
            return Err(format!(
                "内置 Python 不完整：{}\n\
                 常见原因是 Windows 安全中心 / SmartScreen 拦截或隔离了内置运行环境。\n\
                 请在「病毒和威胁防护 → 保护历史」还原该文件，将安装目录加入排除项，再重新运行完整安装包。",
                bundled.display()
            ));
        };
        if !python.is_file() {
            return Err(format!("Python 环境未初始化，请先运行 {}。", platform::setup_script()));
        }
        if managed && !ui {
            let mut setup = Command::new(&python);
            platform::hide_console(&mut setup);
            setup
                .args(["-I", "-B", "-X", "utf8"])
                .arg(resources.join("bootstrap/prepare_workspace.py"))
                .arg(&resources)
                .arg(&app_home)
                .arg("--managed");
            let output = setup.output().map_err(|e| e.to_string())?;
            if !output.status.success() {
                return Err(startup_stderr(&output.stderr, output.status));
            }
        } else if use_data_home && !ui {
            let mut setup = Command::new(&python);
            platform::hide_console(&mut setup);
            setup
                .args(["-B", "-X", "utf8"])
                .arg(root.join("packaging/tauri/workspace_layout.py"))
                .arg(&app_home);
            let output = setup.output().map_err(|e| e.to_string())?;
            if !output.status.success() {
                return Err(startup_stderr(&output.stderr, output.status));
            }
        }
        let service_path = root.join("电力工具箱/bin/toolbox-service.exe");
        let native_service = cfg!(windows) && !ui && service_path.is_file();
        if cfg!(windows) && !ui && !cfg!(debug_assertions) && !native_service {
            return Err("内置 Rust 任务服务不完整，请重新安装完整发行版。".into());
        }
        let mut command = Command::new(if native_service { &service_path } else { &python });
        platform::hide_console(&mut command);
        let entry = root.join(if ui { "desktop/python/native_bridge.py" } else { "desktop/python/service_bridge.py" });
        #[cfg(debug_assertions)]
        let entry = if ui { std::env::var_os("TOOLBOX_UI_TEST_ENTRY").map(PathBuf::from).unwrap_or(entry) } else { entry };
        if native_service {
            command.arg("--workspace").arg(&root).arg("--code-root").arg(&root).arg("--python").arg(&python);
        } else {
            command.args(["-u", "-B"]).arg(entry).arg("--workspace").arg(&root);
        }
        command
            .current_dir(&root)
            .env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .env("PYTHONNOUSERSITE", "1")
            .env("TOOLBOX_PYTHON", &python)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env("TOOLBOX_CODE_ROOT", &root)
            .env("TOOLBOX_APP_VERSION", app.package_info().version.to_string());
        if let Ok(executable) = std::env::current_exe() {
            if cfg!(windows) {
                if let Some(installation) = executable.parent() {
                    command.env("TOOLBOX_INSTALL_ROOT", installation)
                        .env("TOOLBOX_APP_HOME", &app_home)
                        .env("TOOLBOX_HOST_PID", std::process::id().to_string())
                        .env("TOOLBOX_INSTALLED", if managed { "1" } else { "0" });
                }
            }
        }
        if ui { command.arg("--remote-business"); }
        command
            .env_remove("PYTHONHOME")
            .env_remove("PYTHONPATH")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        if use_data_home {
            command.env("TOOLBOX_DATA_ROOT", app_home.join("data"));
        }
        if runtime.is_dir() {
            command
                .env("TOOLBOX_PORTABLE", "1")
                .env("PLAYWRIGHT_BROWSERS_PATH", runtime.join("ms-playwright"))
                .env(
                    "TOOLBOX_NODE",
                    runtime.join(platform::bundled_node()),
                );
            let tcl = runtime.join("python/lib/tcl8.6");
            if tcl.is_dir() {
                command
                    .env("TCL_LIBRARY", tcl)
                    .env("TK_LIBRARY", runtime.join("python/lib/tk8.6"));
            }
        }
        let mut child = command
            .spawn()
            .map_err(|e| format!("无法启动业务进程：{e}"))?;
        let input = Arc::new(Mutex::new(child.stdin.take().ok_or("Python stdin unavailable")?));
        let output = child.stdout.take().ok_or("Python stdout unavailable")?;
        let errors = child.stderr.take().ok_or("Python stderr unavailable")?;
        let pending: Arc<Mutex<HashMap<u64, mpsc::Sender<Value>>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let responses = Arc::clone(&pending);
        let handle = app.clone();
        let reply_input = input.clone();
        let disconnected = Arc::new(AtomicBool::new(false));
        let reader_disconnected = disconnected.clone();
        let stderr = Arc::new(Mutex::new(VecDeque::new()));
        let recent_errors = stderr.clone();
        let stderr_reader = std::thread::spawn(move || {
            for line in BufReader::new(errors).lines().map_while(Result::ok) {
                push_stderr(&mut recent_errors.lock().unwrap(), &line);
            }
        });
        std::thread::spawn(move || {
            for line in BufReader::new(output).lines().map_while(Result::ok) {
                if let Ok(value) = serde_json::from_str::<Value>(&line) {
                    if let Some(rpc) = value.get("rpc").filter(|_| ui) {
                        let rpc = rpc.clone();
                        let handle = handle.clone();
                        let input = reply_input.clone();
                        std::thread::spawn(move || {
                            // UI processes route each request to the current service so
                            // a failed service can be replaced without closing a live UI.
                            let result = handle.state::<State>().process(false).and_then(|service| {
                                service.request(rpc["method"].as_str().unwrap_or(""), rpc["params"].clone())
                            });
                            let reply = match result {
                                Ok(value) => json!({"rpc_reply": rpc["id"], "result": value}),
                                Err(error) => json!({"rpc_reply": rpc["id"], "error": error}),
                            };
                            let _ = input.lock().unwrap().write_all((reply.to_string() + "\n").as_bytes());
                        });
                    } else if let Some(id) = value.get("id").and_then(Value::as_u64) {
                        if let Some(sender) = responses.lock().unwrap().remove(&id) {
                            let _ = sender.send(value);
                        }
                    } else if let Some(event) = value.get("event") {
                        let _ = handle.emit("backend-event", event);
                        if ui && event["kind"] == "native-closed" {
                            finish_after_ui(&handle);
                        }
                    }
                }
            }
            reader_disconnected.store(true, Ordering::Release);
            responses.lock().unwrap().clear();
            if let Some(state) = handle.try_state::<State>() {
                if !state.native_closed.load(Ordering::Acquire) {
                    show_updater(&handle);
                    // The UI may open before the stderr reader consumes the last
                    // lines. Notify it again once the reader reaches EOF.
                    let _ = handle.emit("backend-failed", ());
                    let _ = stderr_reader.join();
                    let _ = handle.emit("backend-failed", ());
                }
            }
        });
        Ok(Arc::new(Self {
            input,
            child: Mutex::new(child),
            pending,
            next_id: AtomicU64::new(1),
            disconnected,
            stderr,
        }))
    }

    fn stopped(&self) -> bool {
        self.child.lock().unwrap().try_wait().ok().flatten().is_some()
    }

    fn kill_and_reap(&self) -> Result<(), String> {
        let mut child = self.child.lock().unwrap();
        match child.try_wait().map_err(|e| e.to_string())? {
            Some(_) => Ok(()),
            None => {
                if let Err(error) = child.kill() {
                    if child.try_wait().ok().flatten().is_none() {
                        return Err(error.to_string());
                    }
                }
                child.wait().map(|_| ()).map_err(|e| e.to_string())
            }
        }
    }

    fn request(&self, method: &str, params: Value) -> Result<Value, String> {
        self.request_with_timeout(method, params, Duration::from_secs(30))
    }

    fn request_with_timeout(&self, method: &str, params: Value, timeout: Duration) -> Result<Value, String> {
        if self
            .child
            .lock()
            .unwrap()
            .try_wait()
            .map_err(|e| e.to_string())?
            .is_some()
        {
            return Err("Python 任务服务已退出".into());
        }
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let (tx, rx) = mpsc::channel();
        {
            let mut pending = self.pending.lock().unwrap();
            if self.disconnected.load(Ordering::Acquire) {
                return Err("任务服务连接已断开".into());
            }
            pending.insert(id, tx);
        }
        let payload = json!({"id":id,"method":method,"params":params}).to_string() + "\n";
        if let Err(error) = self.input.lock().unwrap().write_all(payload.as_bytes()) {
            self.pending.lock().unwrap().remove(&id);
            return Err(error.to_string());
        }
        let response = rx.recv_timeout(timeout).map_err(|e| {
            self.pending.lock().unwrap().remove(&id);
            e.to_string()
        })?;
        if let Some(error) = response.get("error") {
            Err(error.as_str().unwrap_or("Python 操作失败").into())
        } else {
            Ok(response["result"].clone())
        }
    }
}

fn app_home(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    let default_home = app.path().app_data_dir().map_err(|e| e.to_string())?;
    Ok(std::env::var_os("TOOLBOX_APP_HOME").map(PathBuf::from).unwrap_or_else(|| {
        if cfg!(debug_assertions) { default_home.join("development") } else { default_home }
    }))
}

fn push_stderr(lines: &mut VecDeque<String>, line: &str) {
    if lines.len() == 50 {
        lines.pop_front();
    }
    let lower = line.to_ascii_lowercase();
    let sensitive = ["password", "passwd", "token", "secret", "cookie", "authorization",
        "username", "密码", "凭据", "账号"];
    let safe = if sensitive.iter().any(|word| lower.contains(word)) {
        "[可能含登录信息，已隐藏]"
    } else if line.contains("://") && (line.contains('?') || line.contains('@')) {
        "[可能含访问参数的链接，已隐藏]"
    } else {
        line
    };
    lines.push_back(safe.chars().take(2000).collect());
}

fn startup_stderr(stderr: &[u8], status: std::process::ExitStatus) -> String {
    let mut lines = VecDeque::new();
    for line in String::from_utf8_lossy(stderr).lines() {
        push_stderr(&mut lines, line);
    }
    format!("工作区初始化失败（退出代码 {}）\n{}", status.code().unwrap_or(-1),
        lines.into_iter().collect::<Vec<_>>().join("\n"))
}

type Process = Result<Arc<Backend>, String>;

struct State {
    backend: Mutex<Process>,
    ui: Mutex<Process>,
    transition: Mutex<()>,
    native_closed: AtomicBool,
}

impl State {
    fn new() -> Self {
        Self {
            backend: Mutex::new(Err("业务后台尚未启动".into())),
            ui: Mutex::new(Err("桌面界面尚未启动".into())),
            transition: Mutex::new(()),
            native_closed: AtomicBool::new(false),
        }
    }

    fn process(&self, ui: bool) -> Process {
        (if ui { &self.ui } else { &self.backend }).lock().unwrap().clone()
    }

    fn ensure_ui_open(&self) -> Result<(), String> {
        if self.native_closed.load(Ordering::Acquire) {
            return Err("上次工具箱界面已关闭，后台正在结束任务并清理。请稍后重新打开；写入结果待核对，不要重复写入。".into());
        }
        Ok(())
    }

    fn recover(&self, app: &tauri::AppHandle) -> Result<(), String> {
        let _transition = self.transition.lock().unwrap();
        self.ensure_ui_open()?;
        for (ui, slot) in [(false, &self.backend), (true, &self.ui)] {
            let current = slot.lock().unwrap().clone();
            if let Ok(child) = current {
                if !child.stopped() {
                    if !child.disconnected.load(Ordering::Acquire) {
                        continue;
                    }
                    child.kill_and_reap()?;
                }
            }
            let started = Backend::launch(app, ui);
            *slot.lock().unwrap() = started.clone();
            started?;
        }
        Ok(())
    }

    fn failed(&self) -> bool {
        [false, true].into_iter().any(|ui| self.process(ui).map_or(true, |process| {
            process.disconnected.load(Ordering::Acquire) || process.stopped()
        }))
    }
}

fn show_updater(app: &tauri::AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        // The normal Windows UI is Tk. Create WebView2 only for a startup
        // failure, avoiding an idle browser process tree on every launch.
        let window = handle.get_webview_window("main").or_else(|| {
            let config = handle.config().app.windows.iter().find(|w| w.label == "main")?;
            tauri::WebviewWindowBuilder::from_config(&handle, config).ok()?.build().ok()
        });
        if let Some(window) = window {
            let _ = window.set_title("电力工具箱 · 连接异常");
            let _ = window.show();
            let _ = window.set_focus();
        }
    });
}

fn finish_after_ui(app: &tauri::AppHandle) {
    let Some(state) = app.try_state::<State>() else { return; };
    if state.native_closed.swap(true, Ordering::AcqRel) { return; }
    let backend = state.process(false);
    let ui = state.process(true);
    let handle = app.clone();
    std::thread::spawn(move || {
        let deadline = std::time::Instant::now() + Duration::from_secs(60);
        if let Ok(backend) = backend {
            // Give a connected service time to finish a write and exit normally.
            let mut acknowledged = false;
            while !backend.stopped() {
                let remaining = deadline.saturating_duration_since(std::time::Instant::now());
                if remaining.is_zero() { break; }
                if !acknowledged && !backend.disconnected.load(Ordering::Acquire) {
                    acknowledged = backend.request_with_timeout(
                        "shutdown", json!({"cancel": true}), remaining.min(Duration::from_secs(2)),
                    ).is_ok();
                }
                std::thread::sleep(remaining.min(Duration::from_millis(250)));
            }
            if !backend.stopped() {
                if let Err(error) = backend.kill_and_reap() {
                    eprintln!("关闭残留任务服务失败：{error}");
                }
            }
        }
        if let Ok(ui) = ui {
            while !ui.stopped() && std::time::Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(100));
            }
            if !ui.stopped() {
                if let Err(error) = ui.kill_and_reap() {
                    eprintln!("关闭残留桌面界面失败：{error}");
                }
            }
        }
        handle.exit(0);
    });
}

fn request_native(app: &tauri::AppHandle, method: &'static str) {
    let handle = app.clone();
    std::thread::spawn(move || {
        if let Some(state) = handle.try_state::<State>() {
            let result = state.ensure_ui_open()
                .and_then(|_| state.process(true))
                .and_then(|ui| ui.request(method, json!({})));
            if let Err(error) = result {
                let ui_stopped = state.process(true).map_or(true, |ui| {
                    ui.stopped() || ui.disconnected.load(Ordering::Acquire)
                });
                if ui_stopped && (method == "request_close" || method == "installer_close") {
                    finish_after_ui(&handle);
                    return;
                }
                let _ = handle.emit("backend-failed", error);
                show_updater(&handle);
            }
        }
    });
}

#[tauri::command]
async fn native_activate(app: tauri::AppHandle) -> Result<(), String> {
    app.state::<State>().ensure_ui_open()?;
    let ui = app.state::<State>().process(true)?;
    tauri::async_runtime::spawn_blocking(move || ui.request("activate", json!({})))
        .await.map_err(|e| e.to_string())??;
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.set_title("电力工具箱");
        let _ = window.hide();
    }
    Ok(())
}

#[tauri::command]
async fn backend_call(
    method: String,
    params: Value,
    state: tauri::State<'_, State>,
) -> Result<Value, String> {
    if method == "ping" {
        state.ensure_ui_open()?;
        let ui = state.process(true)?;
        if ui.stopped() || ui.disconnected.load(Ordering::Acquire) {
            return Err("桌面界面已退出".into());
        }
    }
    let backend = state.process(false)?;
    tauri::async_runtime::spawn_blocking(move || backend.request(&method, params))
        .await
        .map_err(|e| e.to_string())?
}

#[tauri::command]
async fn restart_backend(app: tauri::AppHandle) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        let state = app.state::<State>();
        state.recover(&app)?;
        state.process(false)?.request("ping", json!({}))?;
        state.process(true)?.request("ping", json!({}))?;
        Ok(())
    }).await.map_err(|e| e.to_string())?
}

#[tauri::command]
fn startup_details(app: tauri::AppHandle, state: tauri::State<'_, State>) -> String {
    let mut details = Vec::new();
    for (ui, label) in [(false, "业务后台"), (true, "桌面界面")] {
        match state.process(ui) {
            Ok(process) => {
                let stderr = process.stderr.lock().unwrap();
                if !stderr.is_empty() || process.disconnected.load(Ordering::Acquire) {
                    details.push(format!("{label}：\n{}", stderr.iter().cloned().collect::<Vec<_>>().join("\n")));
                }
            }
            Err(error) => details.push(format!("{label}：\n{error}")),
        }
    }
    let details = details.join("\n\n");
    if !details.is_empty() {
        if let Ok(directory) = logs_dir(&app) {
            let _ = std::fs::write(directory.join("desktop-recovery.log"), &details);
        }
    }
    details
}

fn logs_dir(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    if let Some(path) = std::env::var_os("TOOLBOX_LOG_DIR") {
        let path = PathBuf::from(path);
        std::fs::create_dir_all(&path).map_err(|e| e.to_string())?;
        return Ok(path);
    }
    let root = if let Some(path) = std::env::var_os("TOOLBOX_WORKSPACE") {
        PathBuf::from(std::env::var_os("TOOLBOX_DATA_ROOT").unwrap_or(path))
    } else {
        app_home(app)?.join("data")
    };
    let logs = root.join("logs");
    std::fs::create_dir_all(&logs).map_err(|e| e.to_string())?;
    Ok(logs)
}

#[tauri::command]
fn open_logs(app: tauri::AppHandle) -> Result<(), String> {
    let logs = logs_dir(&app)?;
    open_path(logs.to_string_lossy().into_owned(), app)
}

#[tauri::command]
fn exit_toolbox(app: tauri::AppHandle) {
    request_native(&app, "request_close");
}

#[tauri::command]
fn open_path(path: String, app: tauri::AppHandle) -> Result<(), String> {
    let path = PathBuf::from(path);
    if !path.exists() {
        return Err("文件或目录不存在".into());
    }
    if !path.is_dir()
        && !["xlsx", "pdf", "png", "docx", "html", "txt", "md", "json"].contains(
            &path
                .extension()
                .and_then(|x| x.to_str())
                .unwrap_or("")
                .to_lowercase()
                .as_str(),
        )
    {
        return Err("不支持直接打开此类文件".into());
    }
    app.opener()
        .open_path(path.to_string_lossy(), None::<&str>)
        .map_err(|e| e.to_string())
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, args, _| {
            if args.iter().any(|arg| arg == "--show-updater") {
                request_native(app, "check_updates");
            } else if args.iter().any(|arg| arg == "--quit") {
                request_native(app, "installer_close");
            } else {
                request_native(app, "activate");
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .setup(|app| {
            app.manage(State::new());
            let failed = app.state::<State>().recover(app.handle()).is_err();
            let open = MenuItem::with_id(app, "open", "打开工具箱", true, None::<&str>)?;
            let update = MenuItem::with_id(app, "update", "检查更新", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "退出工具箱", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&open, &update, &quit])?;
            TrayIconBuilder::new()
                .icon(app.default_window_icon().unwrap().clone())
                .tooltip("电力工具箱")
                .menu(&menu)
                .show_menu_on_left_click(true)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "open" => request_native(app, "activate"),
                    "update" => {
                        request_native(app, "check_updates");
                    }
                    "quit" => request_native(app, "request_close"),
                    _ => {}
                })
                .build(app)?;
            if failed {
                show_updater(app.handle());
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            backend_call,
            open_path,
            native_activate,
            restart_backend,
            startup_details,
            open_logs,
            exit_toolbox
        ])
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let state = window.state::<State>();
                if state.failed() {
                    request_native(window.app_handle(), "request_close");
                } else {
                    let _ = window.hide();
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("无法启动电力工具箱")
        .run(|app, event| {
            if let Some(state) = app.try_state::<State>() {
                match event {
                    tauri::RunEvent::ExitRequested { api, .. } => {
                        if !state.native_closed.load(Ordering::Acquire) {
                            api.prevent_exit();
                            request_native(app, "request_close");
                        }
                    }
                    tauri::RunEvent::Exit => {
                        if let Ok(backend) = state.process(false) {
                            let _ = backend.child.lock().unwrap().try_wait();
                        }
                    }
                    _ => {}
                }
            }
        });
}

#[cfg(test)]
mod service_tests;
