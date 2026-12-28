//! Shared JSON-lines transport for the locally owned task service.
use crate::paths::ToolPaths;
use crate::platform::hide_console;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    io::{BufRead, BufReader, Write},
    process::{Child, ChildStdin, Command, ExitStatus, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc, Arc, Mutex,
    },
    time::Duration,
};

pub enum Notice {
    Event(Value),
    InvalidLine,
    Disconnected,
}

pub const DISCONNECTED_MESSAGE: &str =
    "业务后台已退出。请核对输出后重新启动；写入和上传不会自动重试。";

pub fn service_command(paths: &ToolPaths) -> Result<Command, String> {
    let root = &paths.code_root;
    let python = &paths.python;
    let mut command = match std::env::var("TOOLBOX_SERVICE_BACKEND").as_deref() {
        Ok("python") => {
            let mut command = Command::new(python);
            command
                .args(["-u", "-B"])
                .arg(root.join("desktop/python/service_bridge.py"));
            command
        }
        Ok("rust" | "") | Err(std::env::VarError::NotPresent) => {
            let mut binary = root.join("电力工具箱/bin/toolbox-service.exe");
            if paths.installed.is_none() {
                if let Some(path) = std::env::var_os("TOOLBOX_SOURCE_SERVICE") {
                    binary = path.into();
                }
            }
            if !binary.is_absolute() || !binary.is_file() {
                return Err("缺少 Rust 任务服务，请重新构建或修复安装。".into());
            }
            let mut command = Command::new(binary);
            command
                .arg("--notify")
                .arg("--python")
                .arg(python)
                .arg("--code-root")
                .arg(root);
            command
        }
        _ => return Err("TOOLBOX_SERVICE_BACKEND 仅支持 rust / python".into()),
    };
    hide_console(&mut command);
    command
        .arg("--workspace")
        .arg(root)
        .current_dir(root)
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .env("PYTHONNOUSERSITE", "1")
        .env("TOOLBOX_PYTHON", python)
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .env("TOOLBOX_CODE_ROOT", root)
        .env("TOOLBOX_APP_VERSION", paths.app_version())
        .env_remove("PYTHONHOME")
        .env_remove("PYTHONPATH")
        .env("TOOLBOX_DATA_ROOT", &paths.data_root)
        .env("TOOLBOX_APP_HOME", &paths.app_home)
        .env_remove("TOOLBOX_GPUI_OFFLINE_FIXTURE");
    if let Some(install) = &paths.installed {
        command
            .env("TOOLBOX_PORTABLE", "1")
            .env(
                "TOOLBOX_INSTALLED",
                if install.isolated { "0" } else { "1" },
            )
            .env("TOOLBOX_INSTALL_ROOT", &install.root)
            .env(
                "PLAYWRIGHT_BROWSERS_PATH",
                install.runtime.join("ms-playwright"),
            );
        let node = install.runtime.join("node/node.exe");
        if node.is_file() {
            command.env("TOOLBOX_NODE", node);
        } else {
            command.env_remove("TOOLBOX_NODE");
        }
    } else {
        command
            .env_remove("TOOLBOX_PORTABLE")
            .env_remove("TOOLBOX_INSTALLED")
            .env_remove("TOOLBOX_INSTALL_ROOT");
    }
    Ok(command)
}

pub struct Backend {
    input: Arc<Mutex<ChildStdin>>,
    child: Mutex<Child>,
    pending: Arc<Mutex<HashMap<u64, mpsc::Sender<Value>>>>,
    next_id: AtomicU64,
    disconnected: Arc<AtomicBool>,
}

impl Backend {
    pub fn spawn(
        mut command: Command,
        mut receive: impl FnMut(Notice) + Send + 'static,
    ) -> Result<Arc<Self>, String> {
        command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        let mut child = command
            .spawn()
            .map_err(|e| format!("无法启动任务服务：{e}"))?;
        let input = Arc::new(Mutex::new(
            child.stdin.take().ok_or("任务服务输入管道不可用")?,
        ));
        let output = child.stdout.take().ok_or("任务服务输出管道不可用")?;
        let errors = child.stderr.take().ok_or("任务服务错误管道不可用")?;
        let pending: Arc<Mutex<HashMap<u64, mpsc::Sender<Value>>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let responses = Arc::clone(&pending);
        let disconnected = Arc::new(AtomicBool::new(false));
        let stream_closed = Arc::clone(&disconnected);
        std::thread::spawn(move || {
            for line in BufReader::new(output).lines().map_while(Result::ok) {
                if let Ok(value) = serde_json::from_str::<Value>(&line) {
                    if let Some(id) = value.get("id").and_then(Value::as_u64) {
                        if let Some(sender) = responses.lock().unwrap().remove(&id) {
                            let _ = sender.send(value);
                        }
                    } else if let Some(event) = value.get("event") {
                        receive(Notice::Event(event.clone()));
                    }
                } else {
                    receive(Notice::InvalidLine);
                }
            }
            {
                let mut responses = responses.lock().unwrap();
                stream_closed.store(true, Ordering::Release);
                responses.clear();
            }
            receive(Notice::Disconnected);
        });
        std::thread::spawn(move || {
            let _ = std::io::copy(&mut BufReader::new(errors), &mut std::io::sink());
        });
        Ok(Arc::new(Self {
            input,
            child: Mutex::new(child),
            pending,
            next_id: AtomicU64::new(1),
            disconnected,
        }))
    }

    pub fn is_disconnected(&self) -> bool {
        self.disconnected.load(Ordering::Acquire)
    }

    pub fn request(&self, method: &str, params: Value) -> Result<Value, String> {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let (tx, rx) = mpsc::channel();
        {
            let mut pending = self.pending.lock().unwrap();
            if self.is_disconnected() {
                return Err("任务服务已退出".into());
            }
            pending.insert(id, tx);
        }
        let payload = json!({"id": id, "method": method, "params": params}).to_string() + "\n";
        if let Err(error) = self.input.lock().unwrap().write_all(payload.as_bytes()) {
            self.pending.lock().unwrap().remove(&id);
            if error.kind() == std::io::ErrorKind::BrokenPipe {
                self.disconnected.store(true, Ordering::Release);
            }
            return Err(error.to_string());
        }
        let timeout = Duration::from_secs(30);
        let response = rx.recv_timeout(timeout).map_err(|e| {
            self.pending.lock().unwrap().remove(&id);
            e.to_string()
        })?;
        if let Some(error) = response.get("error") {
            Err(error.as_str().unwrap_or("任务服务操作失败").into())
        } else {
            Ok(response["result"].clone())
        }
    }

    pub fn ping(&self) -> Result<Value, String> {
        self.request("ping", json!({}))
    }

    #[allow(dead_code)]
    pub fn try_wait(&self) -> std::io::Result<Option<ExitStatus>> {
        self.child.lock().unwrap().try_wait()
    }

    pub fn wait(&self) -> std::io::Result<ExitStatus> {
        self.child.lock().unwrap().wait()
    }

    #[allow(dead_code)]
    pub fn kill(&self) -> std::io::Result<()> {
        self.child.lock().unwrap().kill()
    }
}
