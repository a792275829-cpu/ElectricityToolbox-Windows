//! Rust owns release checks and downloads. The transient worker stages patches
//! and coordinates the install decision with the Windows helper.
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    mpsc, Arc,
};
use std::time::Duration;

use serde_json::{json, Value};

use crate::{paths::ToolPaths, redaction::redact, rpc::Backend};

pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Clone, Debug)]
pub struct UpdateProgress {
    pub label: String,
    pub fraction: Option<f32>,
    pub committing: bool,
}

pub fn can_install(paths: &ToolPaths) -> bool {
    paths
        .installed
        .as_ref()
        .is_some_and(|install| !install.isolated && install.root.join("uninstall.exe").is_file())
}

fn worker(paths: &ToolPaths) -> Command {
    let mut command = Command::new(paths.code_root.join("电力工具箱/bin/toolbox-service.exe"));
    crate::platform::hide_console(&mut command);
    command
        .arg("--windows-update-install")
        .current_dir(&paths.code_root)
        .env("TOOLBOX_APP_VERSION", VERSION)
        .env("TOOLBOX_APP_HOME", &paths.app_home)
        .env(
            "TOOLBOX_INSTALLED",
            if can_install(paths) { "1" } else { "0" },
        )
        .env("TOOLBOX_HOST_PID", std::process::id().to_string())
        .env_remove("TOOLBOX_INSTALL_ROOT")
        .env_remove("TOOLBOX_UPDATE_READY_EVENT")
        .stdin(Stdio::null())
        .stderr(Stdio::null());
    if let Some(install) = &paths.installed {
        command.env("TOOLBOX_INSTALL_ROOT", &install.root);
    }
    command
}

pub fn recovery_message(paths: &ToolPaths) -> Option<String> {
    if !can_install(paths) {
        return None;
    }
    let mut command = Command::new(paths.code_root.join("电力工具箱/bin/toolbox-service.exe"));
    crate::platform::hide_console(&mut command);
    let output = command
        .arg("--windows-update-status")
        .env("TOOLBOX_APP_HOME", &paths.app_home)
        .output()
        .ok()?;
    let value: Value = serde_json::from_slice(&output.stdout).ok()?;
    if !output.status.success() || value["kind"] != "recovery" {
        return None;
    }
    value["error"].as_str().map(redact)
}

pub fn open_releases() -> Result<(), String> {
    crate::platform::open_path_or_url(
        "https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases/latest",
    )
}

pub fn install(
    paths: &ToolPaths,
    version: &str,
    service: &Arc<Backend>,
    cancel: Arc<AtomicBool>,
    progress: mpsc::Sender<UpdateProgress>,
) -> Result<bool, String> {
    if !can_install(paths) {
        return Err("请通过正式安装的桌面应用执行更新。".into());
    }
    let tasks = service.request("tasks", json!({}))?;
    if tasks.as_array().is_some_and(|list| {
        list.iter().any(|task| {
            matches!(
                task["state"].as_str(),
                Some("created" | "queued" | "running" | "cancelling")
            )
        })
    }) {
        return Err("请等待正在运行的任务完成后更新。".into());
    }
    let mut child = worker(paths)
        .arg(version)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .map_err(|err| format!("无法启动更新程序：{err}"))?;
    let mut input = child.stdin.take().expect("update worker stdin was piped");
    let output = child.stdout.take().expect("update worker stdout was piped");
    let (send, messages) = mpsc::channel();
    std::thread::spawn(move || {
        for line in BufReader::new(output).lines().map_while(Result::ok) {
            if send.send(line).is_err() {
                break;
            }
        }
    });
    let mut send = |value: Value| writeln!(input, "{value}").and_then(|_| input.flush());
    let mut reserved = false;
    let mut cancellation_sent = false;
    let mut commit_path = None::<PathBuf>;
    let mut result = Err("更新程序在交接完成前退出。".into());

    loop {
        if commit_path.is_none() && !cancellation_sent && cancel.load(Ordering::Acquire) {
            let _ = send(json!({"kind":"cancel"}));
            cancellation_sent = true;
        }
        let line = match messages.recv_timeout(Duration::from_millis(100)) {
            Ok(line) => line,
            Err(mpsc::RecvTimeoutError::Timeout) => continue,
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        };
        let message: Value = match serde_json::from_str(&line) {
            Ok(value) => value,
            Err(_) => break,
        };
        match message["kind"].as_str() {
            Some("progress") => {
                let fraction = message["fraction"]
                    .as_f64()
                    .map(|value| value.clamp(0.0, 1.0) as f32);
                let phase = message["phase"].as_str().unwrap_or("正在准备更新");
                let label = match fraction {
                    Some(value) => format!("{phase} {:.0}%", value * 100.0),
                    None => phase.to_owned(),
                };
                let _ = progress.send(UpdateProgress {
                    label,
                    fraction,
                    committing: false,
                });
            }
            Some("reserve") if !reserved && !cancellation_sent => {
                // Even an ambiguous RPC timeout may have set the service lock.
                reserved = true;
                let reservation = service
                    .request("prepare_update", json!({}))
                    .and_then(|ack| {
                        if ack != true {
                            return Err("后台服务未确认更新锁。".into());
                        }
                        service.ping()
                    });
                match reservation {
                    Ok(ping) if !cancel.load(Ordering::Acquire) => {
                        if send(json!({"kind":"reserved", "ping":ping})).is_err() {
                            break;
                        }
                        let status = match message["mode"].as_str() {
                            Some("delta") => "正在准备增量安装并核对进程",
                            _ => "正在准备完整安装并核对进程",
                        };
                        let fallback = message["fallback"].as_str();
                        let _ = progress.send(UpdateProgress {
                            label: fallback.map_or_else(
                                || status.to_owned(),
                                |reason| format!("{status}（增量不可用：{}）", redact(reason)),
                            ),
                            fraction: None,
                            committing: false,
                        });
                    }
                    Ok(_) => continue,
                    Err(err) => {
                        result = Err(err);
                        let _ = send(json!({"kind":"cancel"}));
                        cancellation_sent = true;
                    }
                }
            }
            Some("ready") if reserved && !cancellation_sent && !cancel.load(Ordering::Acquire) => {
                commit_path = message["decision"].as_str().map(PathBuf::from);
                if commit_path.is_none() || send(json!({"kind":"commit"})).is_err() {
                    break;
                }
                let _ = progress.send(UpdateProgress {
                    label: "正在交接安装并关闭本窗口…".into(),
                    fraction: Some(1.0),
                    committing: true,
                });
            }
            Some("reserve" | "ready") if cancellation_sent || cancel.load(Ordering::Acquire) => (),
            Some("committed") if commit_path.is_some() => {
                result = Ok(true);
                break;
            }
            Some("cancelled") => {
                if cancel.load(Ordering::Acquire) {
                    result = Ok(false);
                }
                break;
            }
            Some("error") => {
                result = Err(redact(message["message"].as_str().unwrap_or("更新失败。")));
                break;
            }
            _ => break,
        }
    }
    drop(input);
    // Reap the transient worker before closing the two planned processes.
    // Otherwise it could keep the old workspace service executable open.
    if (cancel.load(Ordering::Acquire) || cancellation_sent) && commit_path.is_none() {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            match child.try_wait() {
                Ok(Some(_)) | Err(_) => break,
                Ok(None) if std::time::Instant::now() >= deadline => {
                    let _ = child.kill();
                    let _ = child.wait();
                    break;
                }
                Ok(None) => std::thread::sleep(std::time::Duration::from_millis(50)),
            }
        }
    } else {
        let _ = child.wait();
    }
    let decision_committed = commit_path.as_ref().is_some_and(|path| {
        std::fs::read(path)
            .ok()
            .and_then(|raw| serde_json::from_slice::<Value>(&raw).ok())
            .is_some_and(|value| value["action"] == "commit")
    });
    if matches!(result, Ok(true)) || decision_committed {
        // The commit is durable. Even if the close response is lost, exiting
        // the host closes the service pipe and lets the helper enforce its deadline.
        let _ = service.request("finish_update", json!({}));
        return Ok(true);
    }
    if reserved {
        if let Err(abort_err) = service.request("abort_update", json!({})) {
            if result.is_ok() {
                return Err(abort_err);
            }
        }
    }
    result
}
