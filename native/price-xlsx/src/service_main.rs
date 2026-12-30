//! Headless task protocol 3. Rust owns the journal, lifecycle and worker processes.
#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]
mod http_client;
mod market;
mod power_adjust;
mod service_adapter;
mod service_books;
mod service_catalog;
mod service_config;
mod service_diagnostics;
mod service_files;
mod service_history;
mod service_maintenance;
mod service_queue;
mod service_validation;
mod service_wps;
mod update_client;
use service_adapter::Client;
mod service_process;
mod windows_delta;
mod windows_update;
#[cfg(windows)]
mod windows_update_progress;
mod workspace;
use regex::Regex;
use serde_json::{json, Value};
use std::{
    collections::{HashMap, VecDeque},
    fs,
    io::{self, BufRead, BufReader, Write},
    path::PathBuf,
    process::Command,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc, Arc, Mutex, OnceLock,
    },
    thread,
    time::{Duration, Instant},
};

#[derive(Clone)]
struct Config {
    workspace: PathBuf,
    code_root: PathBuf,
    python: PathBuf,
}
impl Config {
    fn data_root(&self) -> PathBuf {
        if self.workspace == self.code_root {
            if let Some(path) = std::env::var_os("TOOLBOX_DATA_ROOT").filter(|s| !s.is_empty()) {
                return service_config::absolute(&PathBuf::from(path));
            }
        }
        self.workspace.clone()
    }
}
struct Task {
    value: Value,
    replay: Value,
    cancelled: Arc<AtomicBool>,
    cooperative: bool,
}
#[derive(Default)]
struct State {
    queue: service_queue::Queue,
    updates: update_client::Checks,
    history: Option<service_history::History>,
    power_adjust: power_adjust::Session,
    notify: Option<mpsc::SyncSender<()>>,
    tasks: HashMap<String, Task>,
    order: Vec<String>,
    requests: HashMap<String, (String, String)>,
    journal: VecDeque<Value>,
    sequence: u64,
    maintenance: bool,
    completed: VecDeque<String>,
}
type Shared = Arc<Mutex<State>>;
static NEXT: AtomicU64 = AtomicU64::new(1);

fn redact(text: &str) -> String {
    static PATTERNS: OnceLock<Vec<(Regex, &'static str)>> = OnceLock::new();
    let patterns = PATTERNS.get_or_init(|| vec![
        (Regex::new(r"(?im)(authorization|cookie|set-cookie)\s*[:=：][^\n]+").unwrap(), "$1: [已隐藏]"),
        (Regex::new(r#"(?i)(["']?(?:password_dpapi|password|passwd|pwd|username|access_token|refresh_token|api_key|apikey|x-auth-token|jsessionid|token|secret|密码|账号)["']?\s*[:=：]\s*)(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[^\s,;&}\n]+)"#).unwrap(), "$1[已隐藏]"),
        (Regex::new(r"(?i)\b(Bearer\s+)\S+").unwrap(), "$1[已隐藏]"),
        (Regex::new(r#"(?i)(--(?:password|username|token|secret)\s+)(?:"[^"]*"|'[^']*'|\S+)"#).unwrap(), "$1[已隐藏]"),
        (Regex::new(r"(?i)((?:https?|socks5h?)://)[^\s/@]+:[^\s/]+@").unwrap(), "$1[已隐藏]@"),
    ]);
    let mut result = text.to_string();
    for (pattern, replacement) in patterns {
        result = pattern.replace_all(&result, *replacement).into_owned();
    }
    static URL: OnceLock<Regex> = OnceLock::new();
    URL.get_or_init(|| Regex::new(r#"https?://[^\s<>"']+"#).unwrap())
        .replace_all(&result, |capture: &regex::Captures| {
            capture[0]
                .split_once('?')
                .map(|(base, _)| format!("{base}?[参数已隐藏]"))
                .unwrap_or_else(|| capture[0].to_string())
        })
        .into_owned()
}

fn active(task: &Value) -> bool {
    matches!(
        task["state"].as_str(),
        Some("created" | "running" | "cancelling")
    )
}
fn parse_worker_error(text: &str) -> Option<Value> {
    let incoming: Value = serde_json::from_str(text).ok()?;
    let incoming = incoming.as_object()?;
    let mut detail = serde_json::Map::new();
    for key in [
        "code",
        "tool_id",
        "action",
        "stage",
        "login_kind",
        "exception_type",
        "message",
        "exit_code",
    ] {
        if let Some(value) = incoming.get(key) {
            let value = match value {
                Value::String(text) => json!(redact(text)),
                Value::Number(_) | Value::Null => value.clone(),
                _ => continue,
            };
            detail.insert(key.to_string(), value);
        }
    }
    if detail.is_empty() {
        None
    } else {
        Some(Value::Object(detail))
    }
}
fn event_redacted(state: &mut State, id: &str, kind: &str, message: &str) {
    state.sequence += 1;
    if let Some(tx) = &state.notify {
        let _ = tx.try_send(());
    }
    let message: String = message.chars().take(16000).collect();
    state.journal.push_back(json!({
        "sequence": state.sequence,
        "task_id": id,
        "kind": kind,
        "message": message,
        "progress": null,
        "created_at": service_history::now(),
    }));
    while state.journal.len() > 2000 {
        state.journal.pop_front();
    }
}
fn event(state: &mut State, id: &str, kind: &str, message: &str) {
    event_redacted(state, id, kind, &redact(message));
}
impl State {
    fn completed(&mut self, id: &str) {
        self.completed.push_back(id.to_owned());
        if self.completed.len() > service_history::LIMIT {
            let old = self.completed.pop_front().unwrap();
            self.tasks.remove(&old);
            self.order.retain(|item| item != &old);
            self.requests.retain(|_, (_, task_id)| task_id != &old);
        }
    }

    fn restore(&mut self, task: Task) -> String {
        let id = task.value["id"].as_str().unwrap().to_string();
        if !self.tasks.contains_key(&id) {
            self.order.push(id.clone());
            self.tasks.insert(id.clone(), task);
            self.completed(&id);
        }
        id
    }

    fn persist(&mut self, id: &str) -> bool {
        if let Some(history) = &mut self.history {
            if history.save(&self.tasks[id], None).is_err() {
                event(
                    self,
                    id,
                    "error",
                    "无法保存任务状态，重启后请先核对执行结果。",
                );
                return false;
            }
        }
        true
    }

    fn cancel(&mut self, id: &str) -> bool {
        let Some(task) = self.tasks.get_mut(id) else {
            return false;
        };
        let waiting = self.queue.waiting(id);
        if (!waiting && task.value["cancellable"] != true)
            || !matches!(task.value["state"].as_str(), Some("created" | "running"))
        {
            return false;
        }
        task.value["state"] = json!("cancelling");
        task.cancelled.store(true, Ordering::Release);
        if waiting {
            self.queue.withdraw(id);
        }
        self.persist(id);
        event(self, id, "state", "cancelling");
        true
    }
}

fn transition(
    shared: &Shared,
    id: &str,
    mut phase: &str,
    mut result: Value,
    mut error: Option<String>,
) {
    let mut state = shared.lock().unwrap();
    let Some(task) = state.tasks.get_mut(id) else {
        return;
    };
    if !active(&task.value) {
        return;
    }
    if phase == "running" && task.value["state"] != "created" {
        return;
    }
    if task.cancelled.load(Ordering::Acquire)
        && (phase == "succeeded" || (phase == "failed" && !task.cooperative))
    {
        phase = "cancelled";
        result = Value::Null;
        error = None;
    }
    let redacted_error = error.as_deref().map(redact);
    let v = &mut task.value;
    v["state"] = json!(phase);
    if phase == "running" {
        v["started_at"] = json!(service_history::now());
        if !state.persist(id) {
            drop(state);
            transition(
                shared,
                id,
                "failed",
                Value::Null,
                Some("任务记录未能保存，已停止启动。请检查磁盘和目录权限。".into()),
            );
            return;
        }
    } else {
        v["finished_at"] = json!(service_history::now());
        let mut outputs = Vec::new();
        for path in result["outputs"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
        {
            if !outputs.contains(&path) {
                outputs.push(path);
            }
        }
        v["outputs"] = json!(outputs);
        v["warnings"] = result["warnings"]
            .as_array()
            .map(|a| {
                Value::Array(
                    a.iter()
                        .map(|item| {
                            item.as_str()
                                .map(|s| json!(redact(s)))
                                .unwrap_or_else(|| item.clone())
                        })
                        .collect(),
                )
            })
            .unwrap_or(json!([]));
        v["message"] = json!(redacted_error
            .clone()
            .unwrap_or_else(|| if phase == "succeeded" {
                redact(result["message"].as_str().unwrap_or("已完成"))
            } else if phase == "cancelled" {
                "任务已取消".to_string()
            } else {
                String::new()
            }));
        v["result"] = result;
        if phase == "failed" {
            if v["error_detail"].is_null() {
                v["error_detail"] = json!({"code":"unknown","stage":"worker","tool_id":v["tool_id"],"action":v["action"]});
            }
            let detail = &v["error_detail"];
            v["pending_verification"] = json!(
                v["cancellable"] == false
                    && !matches!(detail["stage"].as_str(), Some("login" | "validation"))
                    && !detail["login_kind"].as_str().is_some_and(|k| !k.is_empty())
                    && !matches!(detail["code"].as_str(), Some("input" | "dependency"))
            );
        } else {
            v["error_detail"] = Value::Null;
        }
        v["error"] = if phase == "succeeded" {
            Value::Null
        } else {
            v["message"].clone()
        };
        v["can_retry"] = json!(
            phase != "succeeded" && v["pending_verification"] != true && !task.replay.is_null()
        );
        state.persist(id);
        state.queue.remove(id);
        state.completed(id);
    }
    if let Some(text) = &redacted_error {
        event_redacted(&mut state, id, "error", text);
    }
    event(&mut state, id, "state", phase);
}

fn log_line(log: &mut Option<fs::File>, shared: &Shared, id: &str, safe: &str) {
    let failed = log
        .as_mut()
        .is_some_and(|f| writeln!(f, "{}", safe.trim_end_matches(['\r', '\n'])).is_err());
    let mut state = shared.lock().unwrap();
    if failed {
        *log = None;
        event(&mut state, id, "error", "任务日志无法继续保存到磁盘。");
    }
    event_redacted(&mut state, id, "log", safe);
}

fn read_log(config: &Config, path: Option<&str>) -> Result<Value, String> {
    let Some(path) = path else {
        return Ok(json!({"lines":[]}));
    };
    let Ok(target) = fs::canonicalize(path) else {
        return Ok(json!({"lines":[]}));
    };
    let root = fs::canonicalize(config.data_root().join("logs")).map_err(|_| "无法访问日志目录")?;
    if !target.starts_with(root) {
        return Err("日志文件路径不在工作区日志目录内".into());
    }
    let mut lines = VecDeque::new();
    for line in BufReader::new(fs::File::open(target).map_err(|_| "无法打开日志")?).split(b'\n')
    {
        if lines.len() == 2000 {
            lines.pop_front();
        }
        lines.push_back(redact(
            String::from_utf8_lossy(&line.map_err(|_| "无法读取日志")?).trim_end_matches('\r'),
        ));
    }
    Ok(json!({"lines":lines}))
}

fn run_worker(
    config: Config,
    shared: Shared,
    id: String,
    prepared: Value,
    request: Value,
    cancelled: Arc<AtomicBool>,
) {
    if cancelled.load(Ordering::Acquire) {
        transition(&shared, &id, "cancelled", Value::Null, None);
        return;
    }
    transition(&shared, &id, "running", Value::Null, None);
    let log_path = {
        let state = shared.lock().unwrap();
        let Some(task) = state.tasks.get(&id) else {
            return;
        };
        if !active(&task.value) {
            return;
        }
        task.value["log_path"].as_str().map(PathBuf::from)
    };
    let mut log = log_path.and_then(|path| fs::OpenOptions::new().append(true).open(path).ok());
    let tool_name = prepared["name"].as_str().unwrap_or("");
    log_line(
        &mut log,
        &shared,
        &id,
        &format!("任务已开始，正在准备「{tool_name}」运行环境…"),
    );
    let cancel_path = std::env::temp_dir().join(format!(
        "toolbox-native-task-{}-{id}.cancel",
        std::process::id()
    ));
    let cooperative = prepared["cooperative"] == true;
    let pause = cancel_path.with_extension("pause");
    let ack = cancel_path.with_extension("paused");
    let mut signalled = false;
    let mut acknowledged = false;
    let mut owned_child = None;
    let mut failure_detail: Option<Value> = None;
    let mut worker_failed = false;
    let outcome = (|| -> Result<Value, String> {
        if cancelled.load(Ordering::Acquire) {
            return Err("任务已取消".into());
        }
        let mut command = Command::new(&config.python);
        command
            .args(["-u", "-B"])
            .arg(config.code_root.join("desktop/python/task_worker.py"))
            .arg("--workspace")
            .arg(&config.workspace)
            .arg("--request-stdin")
            .current_dir(&config.workspace)
            .env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .env("TOOLBOX_PYTHON", &config.python)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env("TOOLBOX_CLI_PROTOCOL", "1");
        if cooperative {
            command.env("TOOLBOX_TASK_CANCEL_FILE", &cancel_path);
        }
        owned_child = Some(
            service_process::OwnedChild::spawn_if_active(
                &mut command,
                &cancelled,
                request["tool_id"] == "wps-writer",
            )
            .map_err(|e| e.to_string())?,
        );
        let owned = owned_child.as_mut().unwrap();
        serde_json::to_writer(owned.child.stdin.take().unwrap(), &json!({"tool_id":request["tool_id"],"action":request.get("action").cloned().unwrap_or(json!("run")),"values":prepared["values"]})).map_err(|_|"无法传递任务参数".to_owned())?;
        let (sender, receiver) = mpsc::sync_channel::<Option<String>>(128);
        let stdout = owned.child.stdout.take().unwrap();
        let stderr = owned.child.stderr.take().unwrap();
        fn reader(input: impl io::Read + Send + 'static, sender: mpsc::SyncSender<Option<String>>) {
            thread::spawn(move || {
                let mut reader = BufReader::new(input);
                loop {
                    let mut bytes = Vec::new();
                    match reader.read_until(b'\n', &mut bytes) {
                        Ok(0) | Err(_) => break,
                        Ok(_) => {
                            if sender
                                .send(Some(String::from_utf8_lossy(&bytes).replace("\r\n", "\n")))
                                .is_err()
                            {
                                return;
                            }
                        }
                    }
                }
                let _ = sender.send(None);
            });
        }
        reader(stdout, sender.clone());
        reader(stderr, sender);
        let mut ended = 0;
        let mut status = None;
        let mut result = None;
        let mut trace = String::new();
        let mut termination_error = None;
        let mut cancel_sent = false;
        while ended < 2 || status.is_none() {
            if status.is_none() {
                status = owned.child.try_wait().map_err(|e| e.to_string())?;
            }
            let cancelling = cancelled.load(Ordering::Acquire);
            if cooperative && !cancelling && status.is_none() {
                let requested = shared.lock().unwrap().queue.pause_requested(&id);
                if requested && !signalled {
                    signalled = fs::write(&pause, []).is_ok();
                } else if requested && signalled && !acknowledged && ack.exists() {
                    acknowledged = true;
                    let mut state = shared.lock().unwrap();
                    if state.queue.acknowledge(&id) {
                        event(&mut state, &id, "queue", "已到达安全检查点");
                    }
                } else if !requested && signalled && fs::remove_file(&pause).is_ok() {
                    signalled = false;
                }
            }
            if cancelling && cooperative && !cancel_sent && status.is_none() {
                match fs::write(&cancel_path, []) {
                    Ok(()) => cancel_sent = true,
                    Err(_) => {
                        let message = "暂时无法通知业务进程取消，正在重试".to_string();
                        if termination_error.as_ref() != Some(&message) {
                            event(&mut shared.lock().unwrap(), &id, "error", &message);
                            termination_error = Some(message);
                        }
                    }
                }
            }
            if (cancelling && !cooperative) || status.is_some() {
                if let Err(error) = owned.terminate() {
                    let message = format!("后台进程终止尚未确认：{error}");
                    if termination_error.as_ref() != Some(&message) {
                        event(&mut shared.lock().unwrap(), &id, "error", &message);
                        termination_error = Some(message);
                    }
                }
            }
            match receiver.recv_timeout(Duration::from_millis(20)) {
                Ok(None) => ended += 1,
                Ok(Some(line)) => {
                    if let Some(value) = line.strip_prefix("TOOLBOX_RESULT=") {
                        result = Some(
                            serde_json::from_str::<Value>(value)
                                .map_err(|_| "业务完成结果无效".to_string())?,
                        );
                    } else if let Some(detail) = line
                        .strip_prefix("TOOLBOX_ERROR=")
                        .and_then(parse_worker_error)
                    {
                        // A nested CLI's login diagnosis precedes the worker's
                        // generic CalledProcessError. Keep the specific cause.
                        if !failure_detail.as_ref().is_some_and(|v| {
                            v["login_kind"].as_str().is_some_and(|s| !s.is_empty())
                        }) {
                            failure_detail = Some(detail);
                        } else if detail["exit_code"].as_i64().is_some_and(|code| code != 0) {
                            // The outer worker knows the nested command's exit
                            // code even when its generic error is less specific.
                            failure_detail.as_mut().unwrap()["exit_code"] =
                                detail["exit_code"].clone();
                        }
                    } else {
                        let safe = redact(&line);
                        if (!trace.is_empty() || line.contains("Traceback (most recent call last)"))
                            && trace.len() < 16000
                        {
                            trace.extend(
                                safe.chars()
                                    .take(16000usize.saturating_sub(trace.chars().count())),
                            );
                        }
                        log_line(&mut log, &shared, &id, &safe);
                    }
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    thread::sleep(Duration::from_millis(20))
                }
                Err(mpsc::RecvTimeoutError::Timeout) => {}
            }
        }
        let status = status.unwrap();
        if cancelled.load(Ordering::Acquire)
            && (!cooperative || status.success() || status.code() == Some(130))
        {
            return Err("任务已取消".into());
        }
        if !status.success() {
            worker_failed = true;
            let detail = failure_detail
                .get_or_insert_with(|| json!({"code":"external_process","stage":"worker"}));
            if !detail["exit_code"].as_i64().is_some_and(|code| code != 0) {
                detail["exit_code"] = json!(status.code().unwrap_or(-1));
            }
            detail["tool_id"] = request["tool_id"].clone();
            detail["action"] = request.get("action").cloned().unwrap_or(json!("run"));
            return Err(format!(
                "子进程执行失败，退出码 {}{}",
                status.code().unwrap_or(-1),
                if trace.is_empty() {
                    String::new()
                } else {
                    format!("\n{trace}")
                }
            ));
        }
        result
            .filter(|v| !v.is_null())
            .ok_or_else(|| "业务进程未返回完成结果，请核对日志".to_string())
    })();
    if let Some(owned) = owned_child.as_mut() {
        service_process::retry_cleanup(
            || owned.cleanup(Duration::from_secs(2)),
            |error| {
                // Keep running/cancelling so replacement, updates and shutdown stay
                // blocked until every owned process handle confirms completion.
                let mut state = shared.lock().unwrap();
                if let Some(task) = state.tasks.get_mut(&id) {
                    task.value["message"] = json!("后台进程清理尚未确认，保留所有权并重试");
                }
                event(
                    &mut state,
                    &id,
                    "error",
                    &format!("后台进程清理尚未确认：{error}"),
                );
            },
        );
    }
    if cooperative {
        let _ = fs::remove_file(pause);
        let _ = fs::remove_file(ack);
        let _ = fs::remove_file(cancel_path);
    }
    drop(log);
    if cancelled.load(Ordering::Acquire) && !worker_failed {
        transition(&shared, &id, "cancelled", Value::Null, None);
    } else {
        match outcome {
            Ok(result) => transition(&shared, &id, "succeeded", result, None),
            Err(error) => {
                if let Some(task) = shared.lock().unwrap().tasks.get_mut(&id) {
                    task.value["error_detail"] = failure_detail.unwrap_or(Value::Null);
                }
                transition(&shared, &id, "failed", Value::Null, Some(error));
            }
        }
    }
}

fn new_id() -> String {
    format!(
        "{}-{}-{}",
        std::process::id(),
        chrono::Utc::now().timestamp_nanos_opt().unwrap(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    )
}

fn wait_for_slot(shared: &Shared, id: &str, gate: mpsc::Receiver<()>) -> bool {
    // There are two promotion steps, even if the user lowers priority while waiting.
    for _ in 0..2 {
        match gate.recv_timeout(Duration::from_secs(service_queue::AGE_SECONDS)) {
            Ok(()) => return true,
            Err(mpsc::RecvTimeoutError::Disconnected) => return false,
            Err(mpsc::RecvTimeoutError::Timeout) => {
                let mut state = shared.lock().unwrap();
                if state.queue.waiting(id) {
                    state.queue.dispatch();
                    event(&mut state, id, "queue", "已按等待时间更新队列");
                }
            }
        }
    }
    gate.recv().is_ok()
}

fn start(
    config: &Config,
    client: &mut Client,
    shared: &Shared,
    params: &Value,
    closed: &AtomicBool,
) -> Result<Value, String> {
    let request_id = params["request_id"]
        .as_str()
        .filter(|s| !s.is_empty() && s.chars().count() <= 100)
        .ok_or("任务缺少有效请求标识")?;
    let tool = params["tool_id"].as_str().ok_or("工具标识无效")?;
    let priority = service_queue::priority(params.get("priority"))?;
    let action = match params.get("action") {
        None => "run",
        Some(a) => a.as_str().ok_or("操作无效")?,
    };
    let (key, digest) = service_history::request_keys(request_id, params);
    {
        let mut state = shared.lock().unwrap();
        if closed.load(Ordering::Acquire) {
            return Err("工具箱正在退出".into());
        }
        if state.maintenance {
            return Err("工具箱正在更新，请等待更新完成".into());
        }
        if let Some((before, id)) = state.requests.get(&key) {
            return if before == &digest {
                Ok(json!(id))
            } else {
                Err("同一请求标识不能用于不同参数".into())
            };
        }
        let history = state.history.as_ref().ok_or(service_history::UNAVAILABLE)?;
        if let Some(task) = history.lookup(&key, &digest)? {
            return Ok(json!(state.restore(task)));
        }
        if state
            .tasks
            .values()
            .any(|t| active(&t.value) && t.value["tool_id"] == tool)
        {
            return Err("该工具已有任务运行，请等待完成".into());
        }
    }
    let prepared = service_validation::request(config, client, params, true)?;
    if !prepared["confirmation"].as_str().unwrap_or("").is_empty() && params["confirmed"] != true {
        return Err("请先确认上传、覆盖或文件归类操作".into());
    }
    if tool == "private-batch-upload"
        && action == "run"
        && prepared["values"]["batch_review"]
            .as_str()
            .is_none_or(str::is_empty)
    {
        return Err("请先核对上传文件并确认".into());
    }
    let log_path = service_config::new_log(config)?;
    let id = new_id();
    let (ticket, gate) = service_queue::Ticket::new(config, &id, tool, action, &prepared, priority);
    let cancelled = Arc::new(AtomicBool::new(false));
    let task = Task {
        value: json!({"id":id,"tool_id":tool,"action":action,"name":prepared["name"],"state":"created",
            "cancellable":prepared["cancellable"],"created_at":service_history::now(),"started_at":null,
            "finished_at":null,"message":"","result":null,"error":null,"error_detail":null,"outputs":[],
            "progress":null,"log_path":log_path,"pending_verification":false,"can_retry":false}),
        replay: if prepared["cancellable"] == true {
            service_history::replay(tool, action, &prepared["values"])
        } else {
            Value::Null
        },
        cancelled: cancelled.clone(),
        cooperative: prepared["cooperative"] == true,
    };
    {
        let mut state = shared.lock().unwrap();
        state
            .history
            .as_mut()
            .ok_or(service_history::UNAVAILABLE)?
            .save(&task, Some((&key, &digest)))
            .map_err(|error| match error {
                service_history::SaveError::Busy => {
                    "已有任务在其他服务或同一工具中运行，请等待完成"
                }
                _ => "任务记录未能保存，已停止启动。请检查磁盘和目录权限。",
            })?;
        state.tasks.insert(id.clone(), task);
        state.queue.push(ticket);
        state.order.push(id.clone());
        state.requests.insert(key, (digest, id.clone()));
        event(&mut state, &id, "state", "created");
    }
    let (config, worker_state, worker_id, request) =
        (config.clone(), shared.clone(), id.clone(), params.clone());
    if thread::Builder::new()
        .spawn(move || {
            if !wait_for_slot(&worker_state, &worker_id, gate) {
                transition(&worker_state, &worker_id, "cancelled", Value::Null, None);
                return;
            }
            run_worker(
                config,
                worker_state,
                worker_id,
                prepared,
                request,
                cancelled,
            )
        })
        .is_err()
    {
        transition(
            shared,
            &id,
            "failed",
            Value::Null,
            Some("无法启动任务线程".into()),
        );
    }
    Ok(json!(id))
}

fn call(
    config: &Config,
    client: &mut Client,
    shared: &Shared,
    closed: &AtomicBool,
    method: &str,
    params: &Value,
) -> Result<Value, String> {
    if !params.is_object() {
        return Err("请求参数必须是对象".into());
    }
    match method {
        "ping" => Ok(
            json!({"protocol":3,"ui":"headless","engine":"rust","workspace":config.workspace,"pid":std::process::id()}),
        ),
        "start" => start(config, client, shared, params, closed),
        "task.priority" => {
            let id = params["task_id"].as_str().ok_or("任务标识无效")?;
            let priority = service_queue::priority(Some(&params["priority"]))?;
            let mut state = shared.lock().unwrap();
            state.queue.reprioritize(id, priority)?;
            event(&mut state, id, "queue", "已调整任务优先级");
            Ok(json!(true))
        }
        "prepare_task" => service_validation::request(config, client, params, false),
        "ui.requires_credentials" => Ok(json!(service_validation::credentials(params))),
        "task.retry" | "retry" => {
            let mut request = {
                let state = shared.lock().unwrap();
                let task = state
                    .tasks
                    .get(params["task_id"].as_str().unwrap_or(""))
                    .ok_or("找不到该任务的运行记录。")?;
                if task.value["can_retry"] != true || task.replay.is_null() {
                    return Err("该任务没有可重试的运行参数，请先核对结果。".into());
                }
                task.replay.clone()
            };
            if method == "task.retry" {
                return Ok(request);
            }
            request["request_id"] = json!(new_id());
            request["confirmed"] = json!(params["confirmed"] == true);
            start(config, client, shared, &request, closed)
        }
        "tasks.history" => shared
            .lock()
            .unwrap()
            .history
            .as_ref()
            .ok_or(service_history::UNAVAILABLE)?
            .page(params),
        "tasks.maintenance" => {
            let (result, removed) = service_maintenance::maintain(&config.data_root(), params)?;
            if !removed.is_empty() {
                let ids: std::collections::HashSet<&str> =
                    removed.iter().map(String::as_str).collect();
                let mut state = shared.lock().unwrap();
                state
                    .tasks
                    .retain(|id, task| !ids.contains(id.as_str()) || active(&task.value));
                state.order.retain(|id| !ids.contains(id.as_str()));
                state.completed.retain(|id| !ids.contains(id.as_str()));
                state
                    .requests
                    .retain(|_, (_, id)| !ids.contains(id.as_str()));
            }
            Ok(result)
        }
        "ui.logs.read" => {
            let id = params["task_id"].as_str().unwrap_or("");
            let state = shared.lock().unwrap();
            let path = match state.tasks.get(id) {
                Some(t) => t.value["log_path"].as_str().map(str::to_owned),
                None => state
                    .history
                    .as_ref()
                    .ok_or(service_history::UNAVAILABLE)?
                    .log_path(id)?,
            };
            drop(state);
            read_log(config, path.as_deref())
        }
        "wps.review"
            if shared
                .lock()
                .unwrap()
                .tasks
                .values()
                .any(|t| active(&t.value) && t.value["tool_id"] == "wps-writer") =>
        {
            Err("写入任务尚未结束。".into())
        }
        "tasks" => {
            let state = shared.lock().unwrap();
            if state.history.is_none() {
                return Err(service_history::UNAVAILABLE.into());
            }
            Ok(Value::Array(
                state
                    .order
                    .iter()
                    .map(|id| state.queue.snapshot(id, state.tasks[id].value.clone()))
                    .collect(),
            ))
        }
        "events" => {
            let cursor = match params.get("after") {
                None => 0,
                Some(cursor) => cursor.as_u64().ok_or("事件游标无效")?,
            };
            let state = shared.lock().unwrap();
            let oldest = state
                .journal
                .front()
                .and_then(|v| v["sequence"].as_u64())
                .unwrap_or(state.sequence + 1);
            Ok(
                json!({"cursor":state.sequence,"truncated":cursor < oldest - 1,"pending":0,"events":state.journal.iter().filter(|v| v["sequence"].as_u64().unwrap() > cursor).cloned().collect::<Vec<_>>()}),
            )
        }
        "cancel" => Ok(json!(shared
            .lock()
            .unwrap()
            .cancel(params["task_id"].as_str().unwrap_or("")))),
        "activate" | "prepare_update" | "abort_update" | "updates.abort" => {
            let mut state = shared.lock().unwrap();
            if method == "prepare_update" {
                if state.tasks.values().any(|t| active(&t.value))
                    || state
                        .history
                        .as_ref()
                        .ok_or(service_history::UNAVAILABLE)?
                        .has_unfinished()?
                {
                    return Err("请等待正在运行的任务完成后更新".into());
                }
                state.maintenance = true;
            } else if method != "activate" {
                state.maintenance = false;
            }
            Ok(json!(true))
        }
        "request_close" | "shutdown" | "installer_close" | "finish_update" => {
            {
                let mut state = shared.lock().unwrap();
                let tasks: Vec<_> = state.tasks.values().filter(|t| active(&t.value)).collect();
                if !tasks.is_empty() && (method != "shutdown" || params["cancel"] != true) {
                    return Err("仍有任务运行，请先结束任务或确认取消".into());
                }
                if tasks.iter().any(|t| {
                    t.value["cancellable"] != true
                        && !state.queue.waiting(t.value["id"].as_str().unwrap_or(""))
                }) {
                    return Err("仍有不可安全中断的写入任务，请等待完成".into());
                }
                let ids: Vec<_> = tasks
                    .into_iter()
                    .map(|t| t.value["id"].as_str().unwrap().to_owned())
                    .collect();
                for id in ids {
                    state.cancel(&id);
                }
            }
            let deadline = Instant::now() + Duration::from_secs(5);
            while shared
                .lock()
                .unwrap()
                .tasks
                .values()
                .any(|t| active(&t.value))
            {
                if Instant::now() >= deadline {
                    return Err("后台任务尚未退出，请稍后重试".into());
                }
                thread::sleep(Duration::from_millis(10));
            }
            closed.store(true, Ordering::Release);
            Ok(json!(true))
        }
        "check_updates" | "updates.check" => {
            let checks = shared.lock().unwrap().updates.clone();
            checks.check(service_catalog::version(config))
        }
        "updates.status" => Ok(shared.lock().unwrap().updates.status()),
        value if value.starts_with("power_adjust.") => {
            shared
                .lock()
                .unwrap()
                .power_adjust
                .call(config, method, params)
        }
        value if value.starts_with("updates.") => {
            Err("Windows 版请运行新版安装程序进行更新".into())
        }
        value if value.starts_with("__") => Err("不支持的服务操作".into()),
        _ => client.call(config, method, params),
    }
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.get(1).is_some_and(|s| s == "--power-adjust-book") {
        if let Err(error) = power_adjust::station_book::run() {
            eprintln!("{error}");
            std::process::exit(1);
        }
        return;
    }
    if args.get(1).is_some_and(|s| s == "--prepare-workspace") {
        if let Err(error) = workspace::command(&args[2..]) {
            eprintln!("工作区初始化失败：{}", redact(&error.to_string()));
            std::process::exit(2);
        }
        return;
    }
    if matches!(
        args.get(1).map(String::as_str),
        Some("--windows-update-download" | "--windows-update-status" | "--windows-update-install")
    ) {
        match update_client::command(&args[1..]) {
            Ok(result) => {
                send(result);
            }
            Err(error) => {
                send(json!({"kind":"error","message":redact(&error)}));
                std::process::exit(2);
            }
        }
        return;
    }
    #[cfg(windows)]
    if args
        .get(1)
        .is_some_and(|arg| arg == "--windows-update-recover")
    {
        if let Err(error) = windows_update::recover() {
            eprintln!("Windows 更新恢复未完成：{error}");
            std::process::exit(2);
        }
        return;
    }
    if let Some(path) = args
        .windows(2)
        .find(|pair| pair[0] == "--windows-update-helper")
    {
        if let Err(error) = windows_update::run(std::path::Path::new(&path[1])) {
            eprintln!("Windows 更新未完成：{error}");
            std::process::exit(2);
        }
        return;
    }
    let arg = |name: &str| {
        args.windows(2)
            .find(|pair| pair[0] == name)
            .map(|pair| PathBuf::from(&pair[1]))
    };
    let workspace = service_config::absolute(
        &arg("--workspace").unwrap_or_else(|| std::env::current_dir().unwrap()),
    );
    let config = Config {
        code_root: arg("--code-root")
            .map(|root| service_config::absolute(&root))
            .unwrap_or_else(|| workspace.clone()),
        workspace,
        python: arg("--python")
            .or_else(|| std::env::var_os("TOOLBOX_PYTHON").map(PathBuf::from))
            .unwrap_or_else(|| PathBuf::from(if cfg!(windows) { "python" } else { "python3" })),
    };
    let mut state = State::default();
    if let Ok((history, records)) =
        service_history::History::open(&config.data_root().join(".toolbox/task_history.sqlite3"))
    {
        state.history = Some(history);
        for task in records {
            state.restore(task);
        }
    }
    let shared = Arc::new(Mutex::new(state));
    let closed = AtomicBool::new(false);
    let mut client = Client::default();
    let (readers, threads) = service_adapter::readers(&config);
    send(json!({"event":{"kind":"service-ready","protocol":3,"engine":"rust"}}));
    let notifier = if args.iter().any(|a| a == "--notify") {
        let (sender, wake) = mpsc::sync_channel(1);
        shared.lock().unwrap().notify = Some(sender);
        Some(thread::spawn(move || {
            while wake.recv().is_ok() {
                thread::sleep(Duration::from_millis(60));
                while wake.try_recv().is_ok() {}
                if !send(json!({"event":{"kind":"tasks-changed"}})) {
                    break;
                }
            }
        }))
    } else {
        None
    };
    for line in io::stdin().lock().lines() {
        let Ok(line) = line else { break };
        let request: Value = serde_json::from_str(&line).unwrap_or(Value::Null);
        let Some(method) = request["method"].as_str() else {
            if !send(json!({"id":null,"error":"请求格式无效"})) {
                break;
            }
            continue;
        };
        let result = if service_adapter::read_only(method)
            && request.get("params").is_none_or(Value::is_object)
        {
            if readers.try_send(request.clone()).is_ok() {
                continue;
            }
            Err("正在读取多个文件，请稍后重试".to_string())
        } else {
            call(
                &config,
                &mut client,
                &shared,
                &closed,
                method,
                request.get("params").unwrap_or(&json!({})),
            )
        };
        let row = match result {
            Ok(result) => json!({"id":request["id"],"result":result}),
            Err(error) => json!({"id":request["id"],"error":redact(&error)}),
        };
        if !send(row) || closed.load(Ordering::Acquire) {
            break;
        }
    }
    // Losing the host never interrupts an in-flight workbook write.
    {
        let mut state = shared.lock().unwrap();
        let ids: Vec<_> = state
            .tasks
            .iter()
            .filter(|(id, t)| (state.queue.waiting(id) || !t.cooperative) && active(&t.value))
            .map(|(id, _)| id.clone())
            .collect();
        for id in ids {
            state.cancel(&id);
        }
    }
    while shared
        .lock()
        .unwrap()
        .tasks
        .values()
        .any(|t| active(&t.value))
    {
        thread::sleep(Duration::from_millis(20));
    }
    shared.lock().unwrap().notify.take();
    if let Some(thread) = notifier {
        let _ = thread.join();
    }
    drop(readers);
    for t in threads {
        let _ = t.join();
    }
    drop(client);
    send(json!({"event":{"kind":"service-closed"}}));
}

fn send(row: Value) -> bool {
    let mut output = io::stdout().lock();
    writeln!(output, "{row}").is_ok() && output.flush().is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn worker_errors_are_validated_redacted_and_allowlisted() {
        for text in ["not-json", "null", "[]", r#"{"unexpected":"value"}"#] {
            assert!(parse_worker_error(text).is_none());
        }
        let detail = parse_worker_error(r#"{"login_kind":"verification","message":"password=synthetic-secret","password":"synthetic-secret","exit_code":7}"#).unwrap();
        assert_eq!(detail["login_kind"], "verification");
        assert_eq!(detail["exit_code"], 7);
        assert_eq!(detail["message"], "password=[已隐藏]");
        assert!(detail.get("password").is_none());
    }

    #[test]
    fn successful_snapshot_exposes_ordered_output_paths_and_redacts_message() {
        let shared: Shared = Arc::new(Mutex::new(State::default()));
        shared.lock().unwrap().tasks.insert(
            "task".into(),
            Task {
                replay: Value::Null,
                value: json!({"state":"running"}),
                cancelled: Arc::new(AtomicBool::new(false)),
                cooperative: false,
            },
        );
        transition(
            &shared,
            "task",
            "succeeded",
            json!({
                "message": "password=synthetic-secret",
                "outputs": ["交易输出/分析报告.html", "预测结果/MAE.json", "交易输出/分析报告.html", null]
            }),
            None,
        );
        let state = shared.lock().unwrap();
        assert_eq!(state.tasks["task"].value["message"], "password=[已隐藏]");
        assert_eq!(
            state.tasks["task"].value["outputs"],
            json!(["交易输出/分析报告.html", "预测结果/MAE.json"])
        );
    }

    #[test]
    fn accepted_cancellation_cannot_be_overwritten_by_completion() {
        let shared: Shared = Arc::new(Mutex::new(State::default()));
        shared.lock().unwrap().tasks.insert("task".into(), Task {
            replay:Value::Null,value: json!({"state":"cancelling","cancellable":true,"error_detail":{"login_kind":"network"}}),
            cancelled: Arc::new(AtomicBool::new(true)),
            cooperative: false,
        });
        transition(
            &shared,
            "task",
            "succeeded",
            json!({"message":"done","outputs":["分析报告.html"]}),
            None,
        );
        assert_eq!(
            shared.lock().unwrap().tasks["task"].value["state"],
            "cancelled"
        );
        assert_eq!(
            shared.lock().unwrap().tasks["task"].value["outputs"],
            json!([])
        );
        assert!(shared.lock().unwrap().tasks["task"].value["error_detail"].is_null());
    }

    #[test]
    fn cooperative_cancellation_preserves_a_failure_during_the_current_step() {
        let shared: Shared = Arc::new(Mutex::new(State::default()));
        shared.lock().unwrap().tasks.insert(
            "task".into(),
            Task {
                replay: Value::Null,
                value: json!({"state":"cancelling"}),
                cancelled: Arc::new(AtomicBool::new(true)),
                cooperative: true,
            },
        );
        transition(
            &shared,
            "task",
            "failed",
            Value::Null,
            Some("保存结果待核对".into()),
        );
        assert_eq!(
            shared.lock().unwrap().tasks["task"].value["state"],
            "failed"
        );
    }

    #[test]
    fn terminal_state_cannot_be_reopened_or_cancelled() {
        let shared = Arc::new(Mutex::new(State::default()));
        shared.lock().unwrap().tasks.insert(
            "task".into(),
            Task {
                replay: Value::Null,
                value: json!({"state":"succeeded","cancellable":true}),
                cancelled: Arc::new(AtomicBool::new(false)),
                cooperative: false,
            },
        );
        transition(&shared, "task", "running", Value::Null, None);
        transition(
            &shared,
            "task",
            "failed",
            Value::Null,
            Some("late failure".into()),
        );
        let mut state = shared.lock().unwrap();
        assert!(!state.cancel("task"));
        assert_eq!(state.tasks["task"].value["state"], "succeeded");
        assert!(state.journal.is_empty());
    }

    #[test]
    fn stdin_transport_never_touches_a_legacy_request_file() {
        let id = format!(
            "existing-request-test-{}",
            NEXT.fetch_add(1, Ordering::Relaxed)
        );
        let path = std::env::temp_dir().join(format!(
            "toolbox-native-task-{}-{id}.json",
            std::process::id()
        ));
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&path)
            .unwrap();
        file.write_all(b"existing-request").unwrap();
        drop(file);
        let shared: Shared = Arc::new(Mutex::new(State::default()));
        let cancelled = Arc::new(AtomicBool::new(false));
        shared.lock().unwrap().tasks.insert(
            id.clone(),
            Task {
                replay: Value::Null,
                value: json!({"state":"created"}),
                cancelled: cancelled.clone(),
                cooperative: false,
            },
        );
        let config = Config {
            workspace: std::env::temp_dir(),
            code_root: std::env::temp_dir(),
            python: PathBuf::from("never-run"),
        };
        run_worker(config, shared, id, json!({}), json!({}), cancelled);
        let content = fs::read(&path);
        let _ = fs::remove_file(path);
        assert_eq!(content.unwrap(), b"existing-request");
    }
}
