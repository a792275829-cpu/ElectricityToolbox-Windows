//! The UI adapter keeps account verification and editor sessions alive.
//! A separate bounded pool keeps slow read-only calls off the control pipe.
use super::{redact, send, service_process, Config};
use serde_json::{json, Value};
use std::{
    io::{self, BufRead, BufReader, Write},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
    sync::{atomic::AtomicBool, mpsc, Arc, Mutex},
    thread,
};

enum AdapterProcess {
    Control(Child),
    LocalReader(service_process::OwnedChild),
}

struct Adapter {
    process: AdapterProcess,
    input: Option<ChildStdin>,
    output: BufReader<ChildStdout>,
}

impl Adapter {
    fn spawn(config: &Config, local_read: bool) -> io::Result<Self> {
        let mut command = Command::new(&config.python);
        command
            .args(["-u", "-B"])
            .arg(config.code_root.join("desktop/python/service_compat.py"))
            .arg("--serve")
            .arg("--workspace")
            .arg(&config.workspace)
            .current_dir(&config.workspace)
            .env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .env("TOOLBOX_PYTHON", &config.python)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        let mut process = if local_read {
            command.arg("--local-read");
            AdapterProcess::LocalReader(service_process::OwnedChild::spawn(
                &mut command,
                &AtomicBool::new(false),
                false,
            )?)
        } else {
            service_process::hide_console(&mut command);
            AdapterProcess::Control(command.spawn()?)
        };
        let child = match &mut process {
            AdapterProcess::Control(child) => child,
            AdapterProcess::LocalReader(reader) => &mut reader.child,
        };
        let input = child.stdin.take();
        let output = BufReader::new(child.stdout.take().unwrap());
        Ok(Self {
            process,
            input,
            output,
        })
    }

    fn exchange(&mut self, method: &str, params: &Value) -> io::Result<Value> {
        let input = self.input.as_mut().unwrap();
        writeln!(input, "{}", json!({"method":method,"params":params}))?;
        input.flush()?;
        let mut line = String::new();
        self.output.read_line(&mut line)?;
        let reply: Value = serde_json::from_str(&line)?;
        if reply.get("result").is_some() ^ reply["error"].is_string() {
            Ok(reply)
        } else {
            Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "无效的适配进程响应",
            ))
        }
    }
}

impl Drop for Adapter {
    fn drop(&mut self) {
        drop(self.input.take());
        if let AdapterProcess::Control(child) = &mut self.process {
            let _ = child.wait();
        }
    }
}

#[derive(Default)]
pub struct Client {
    adapter: Option<Adapter>,
    idle_reader: Arc<Mutex<Option<Adapter>>>,
}
impl Client {
    pub fn call(&mut self, config: &Config, method: &str, params: &Value) -> Result<Value, String> {
        use super::{
            service_catalog as catalog, service_config as prefs, service_files as files,
            service_wps,
        };
        match method {
            "catalog" | "ui.bootstrap" => catalog::catalog(config, method == "ui.bootstrap"),
            "health.startup" => Ok(json!({"version":catalog::version(config)})),
            "ui.navigation.save" => {
                if !catalog::templates()
                    .iter()
                    .any(|t| t["id"] == params["tool_id"])
                {
                    return Err("未知工具".into());
                }
                prefs::save(
                    &prefs::settings(config, "desktop_view.json"),
                    &json!({"last_tool":params["tool_id"]}),
                )
            }
            "ui.dialog.directory" | "ui.dialog.remember" => prefs::dialog(config, method, params),
            "ui.date.normalize" => Ok(json!(files::input_date(&params["value"])?.to_string())),
            "ui.daily.output" => Ok(json!(files::pdf_output(&prefs::expand(
                params["path"].as_str().ok_or("缺少文件路径")?
            )))),
            "ui.business.directory" => prefs::business(config, params),
            "ui.output.directory" => prefs::output(config, params),
            "online_energy.settings" => {
                let dir = prefs::directory(config, "online-energy")?;
                Ok(json!({"output_dir":dir,"output_exists":dir.is_dir()}))
            }
            "auto_match" | "ui.trade.match" | "ui.report.match" | "ui.daily.context"
            | "ui.group.inspect" => files::matches(config, method, params),
            "ui.local.sheets" => files::sheets(config, params),
            "ui.market.report_date" => {
                let raw = params["path"].as_str().unwrap_or_default().trim();
                if raw.is_empty() {
                    return Err("请先选择 D 日收益表，报告日期将自动识别。".into());
                }
                let path = prefs::resolve(config, &prefs::expand(raw));
                match super::service_books::report_date(&path)? {
                    Some(date) => Ok(date),
                    None => self.local_read(config, method, params),
                }
            }
            "ui.daily.date" => match files::pdf_date(config, params)? {
                Some(value) => Ok(json!(value)),
                None => self.local_read(config, method, params),
            },
            "diagnostics" | "ui.diagnostics" => {
                super::service_diagnostics::run(config, method, params)
            }
            "ui.logs.save" => prefs::export_log(config, params),
            "ui.updates.page" => open_releases_page(params),
            "ui.market.fields" => {
                Ok(super::market::execute(&json!({"action":"fields"}))?["fields"].take())
            }
            "ui.market.preview" => super::market::execute(&json!({
                "action":"normalize","data":params.get("data").ok_or("缺少市场数据")?,
                "report_date":files::input_date(&params["date"])?.to_string()
            })),
            "wps.get" | "wps.save" | "wps.import" | "wps.export" => {
                service_wps::config(config, method, params)
            }
            "wps.recovery" => service_wps::recovery(config, params),
            "ui.wps.login_status" => match service_wps::local_status(config, params)? {
                Some(status) => Ok(status),
                None => self.python(config, method, params),
            },
            "ui.wps.region.validate" => Ok(service_wps::region(params)),
            _ => self.python(config, method, params),
        }
    }

    pub fn python(
        &mut self,
        config: &Config,
        method: &str,
        params: &Value,
    ) -> Result<Value, String> {
        if self.adapter.is_none() {
            self.adapter = Some(
                Adapter::spawn(config, false).map_err(|e| format!("无法启动业务适配进程：{e}"))?,
            );
        }
        let reply = self
            .adapter
            .as_mut()
            .unwrap()
            .exchange(method, params)
            .map_err(|_| {
                // Never automatically repeat an ambiguous write.
                self.adapter.take();
                "业务适配进程连接中断，请核对结果后重试".to_owned()
            })?;
        result(reply)
    }

    fn local_read(&self, config: &Config, method: &str, params: &Value) -> Result<Value, String> {
        let idle = self.idle_reader.lock().unwrap().take();
        let mut reader = match idle {
            Some(reader) => reader,
            None => {
                Adapter::spawn(config, true).map_err(|e| format!("无法启动本地只读进程：{e}"))?
            }
        };
        let reply = reader
            .exchange(method, params)
            .map_err(|_| "本地只读进程连接中断，请重新读取".to_owned())?;
        let mut idle = self.idle_reader.lock().unwrap();
        if idle.is_none() {
            *idle = Some(reader);
        }
        result(reply)
    }
}

fn result(mut reply: Value) -> Result<Value, String> {
    match reply["error"].as_str() {
        Some(error) => Err(error.to_owned()),
        None => Ok(reply["result"].take()),
    }
}

const WINDOWS_RELEASES_PREFIXES: [&str; 2] = [
    "https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases",
    "https://github.com/a792275829-cpu/electricity_toolbox-Windows/releases",
];

fn valid_releases_url(url: &str) -> bool {
    if url.is_empty()
        || url.chars().any(|c| c.is_control() || c.is_whitespace())
        || url.contains('\\')
        || url.contains('?')
        || url.contains('#')
    {
        return false;
    }
    let Some(rest) = WINDOWS_RELEASES_PREFIXES
        .iter()
        .find_map(|prefix| url.strip_prefix(prefix))
    else {
        return false;
    };
    if !rest.is_empty() && !rest.starts_with('/') {
        return false;
    }
    let lower = rest.to_ascii_lowercase();
    if lower.contains("%2e") || lower.contains("%2f") || lower.contains("%5c") {
        return false;
    }
    !rest
        .split('/')
        .any(|segment| segment == "." || segment == "..")
}

fn open_releases_page(params: &Value) -> Result<Value, String> {
    let url = params
        .get("url")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if !valid_releases_url(url) {
        return Err("发布页面地址无效".into());
    }
    #[cfg(windows)]
    {
        #[link(name = "shell32")]
        unsafe extern "system" {
            fn ShellExecuteW(
                hwnd: *mut std::ffi::c_void,
                operation: *const u16,
                file: *const u16,
                parameters: *const u16,
                directory: *const u16,
                show_cmd: i32,
            ) -> isize;
        }
        let op: Vec<u16> = "open\0".encode_utf16().collect();
        let target: Vec<u16> = url.encode_utf16().chain(std::iter::once(0)).collect();
        let rc = unsafe {
            ShellExecuteW(
                std::ptr::null_mut(),
                op.as_ptr(),
                target.as_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                1, // SW_SHOWNORMAL
            )
        };
        Ok(json!(rc > 32))
    }
    #[cfg(not(windows))]
    {
        Err("仅支持 Windows 浏览器打开".into())
    }
}

pub fn read_only(method: &str) -> bool {
    matches!(
        method,
        "ui.local.sheets"
            | "ui.market.report_date"
            | "auto_match"
            | "ui.trade.match"
            | "ui.report.match"
            | "ui.diagnostics"
            | "diagnostics"
            | "ui.group.inspect"
            | "ui.daily.date"
            | "ui.daily.context"
    )
}

pub fn readers(config: &Config) -> (mpsc::SyncSender<Value>, Vec<thread::JoinHandle<()>>) {
    let (sender, receiver) = mpsc::sync_channel::<Value>(12);
    let receiver = Arc::new(Mutex::new(receiver));
    let idle_reader = Arc::new(Mutex::new(None));
    let workers = (0..4)
        .map(|_| {
            let receiver = receiver.clone();
            let config = config.clone();
            let idle_reader = idle_reader.clone();
            thread::spawn(move || {
                let mut client = Client {
                    adapter: None,
                    idle_reader,
                };
                loop {
                    let request = receiver.lock().unwrap().recv();
                    let Ok(request) = request else { break };
                    let reply = match client.call(
                        &config,
                        request["method"].as_str().unwrap(),
                        request.get("params").unwrap_or(&json!({})),
                    ) {
                        Ok(result) => json!({"id":request["id"],"result":result}),
                        Err(error) => json!({"id":request["id"],"error":redact(&error)}),
                    };
                    if !send(reply) {
                        break;
                    }
                }
            })
        })
        .collect();
    (sender, workers)
}
