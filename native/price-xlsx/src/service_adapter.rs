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
        match method {
            "ui.market.report_date" | "ui.daily.date" => self.local_read(config, method, params),
            "tasks.maintenance" => self.python(
                config,
                method,
                &json!({"action":params.get("action").cloned().unwrap_or(json!("status")),
                    "policy":params["policy"],"data_root":config.data_root()}),
            ),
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
            | "ui.wps.login_status"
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
