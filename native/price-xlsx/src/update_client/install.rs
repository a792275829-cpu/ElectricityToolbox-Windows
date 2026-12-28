//! Transient worker: only a confirmed, durable commit transfers ownership to the helper.
use super::*;
use crate::{
    service_config::{absolute, save},
    windows_delta::{self, Stage},
};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::{self, BufRead},
    os::windows::process::CommandExt,
    process::{Child, Command, Stdio},
    sync::mpsc,
    time::Instant,
};
const SERVICE: &str = "app/电力工具箱/bin/toolbox-service.exe";

struct Controls {
    cancel: Arc<AtomicBool>,
    input: mpsc::Receiver<Value>,
}
impl Controls {
    fn start() -> Self {
        let cancel = Arc::new(AtomicBool::new(false));
        let stop = cancel.clone();
        let (tx, input) = mpsc::channel();
        thread::spawn(move || {
            for line in io::stdin().lock().lines().map_while(Result::ok) {
                let Ok(row) = serde_json::from_str::<Value>(&line) else {
                    break;
                };
                if row["kind"] == "cancel" || tx.send(row).is_err() {
                    break;
                }
            }
            stop.store(true, Ordering::Release);
        });
        Self { cancel, input }
    }
    fn receive(&self, kind: &str) -> Result<Value, String> {
        let msg = self
            .input
            .recv_timeout(Duration::from_secs(25))
            .map_err(|_| "更新交接超时或已断开")?;
        cancelled(&self.cancel)?;
        if msg["kind"] != kind {
            return Err("更新交接指令顺序错误".into());
        }
        Ok(msg)
    }
}

pub(super) struct Package {
    pub(super) asset: Asset,
    pub(super) stage: Option<Stage>,
    pub(super) reason: Option<String>,
}
impl Attempt<'_> {
    pub(super) async fn package(
        &self,
        version: &str,
        mut progress: impl FnMut(&str, f64),
    ) -> Result<Package, String> {
        let target = version.trim_start_matches('v');
        let log = self.home.join("state/windows-update-fallback.json");
        let _ = fs::remove_file(&log);
        let Downloaded {
            release,
            patches,
            mut fallback,
        } = self.fetch(version, false, &mut progress).await?;
        let mut asset = release.asset;
        if !patches.is_empty() {
            match windows_delta::prepare(
                self.root,
                self.files.work,
                &patches,
                self.current,
                target,
                self.files.cancel,
                |p| progress("复用运行环境并校验新版本", 0.7 + p * 0.3),
            ) {
                Ok(stage) => {
                    let name = "delta-plan.json";
                    let size = windows_delta::plain(&self.files.work.join(name))?.len();
                    let plan = Asset {
                        name: name.into(),
                        digest: format!("sha256:{}", stage.plan_hash),
                        size,
                        browser_download_url: String::new(),
                    };
                    return Ok(Package {
                        asset: plan,
                        stage: Some(stage),
                        reason: None,
                    });
                }
                Err(error) => {
                    cancelled(self.files.cancel)?;
                    fallback = Some(error);
                    // Recheck the live release before falling back. A changed target must stop the update.
                    asset = self.fetch(version, true, progress).await?.release.asset;
                }
            }
        }
        let reason = fallback.map(|e| crate::redact(&e).chars().take(500).collect::<String>());
        if let Some(why) = &reason {
            let _ = save(
                &log,
                &json!({"current":self.current,"version":target,"reason":why,
                "time":chrono::Local::now().format("%Y-%m-%dT%H:%M:%S").to_string()}),
            );
        }
        Ok(Package {
            asset,
            reason,
            stage: None,
        })
    }

    pub(super) fn plan(
        &self,
        package: &Package,
        host: u32,
        ping: &Value,
        version: &str,
    ) -> Result<Value, String> {
        let bad = "界面与更新后台不匹配";
        let service = ping["pid"]
            .as_u64()
            .and_then(|v| u32::try_from(v).ok())
            .filter(|p| *p != 0 && *p != host)
            .ok_or(bad)?;
        if host == 0 || ping["protocol"] != 3 {
            return Err(bad.into());
        }
        let image = match ping["engine"].as_str() {
            Some("rust") => self.home.join(SERVICE),
            Some("python") => self.root.join("payload/runtime/python/python.exe"),
            _ => return Err(bad.into()),
        };
        let installer = self.files.work.join(&package.asset.name);
        cache::copy_verified(&installer, &package.asset, None, self.files.cancel)?;
        let token = package
            .stage
            .as_ref()
            .map(|s| s.token.clone())
            .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
        let mut plan = json!({"schema":if package.stage.is_some(){4}else{3},"installer":installer,
        "sha256":package.asset.hash(),"size":package.asset.size,"version":version.trim_start_matches('v'),
        "target_dir":self.root,"app_home":self.home,"token":token,"processes":[
          {"role":"host","pid":host,"path":self.root.join("electricity-toolbox.exe")},
          {"role":"service","pid":service,"path":image}
        ]});
        if let Some(stage) = &package.stage {
            plan["staging_dir"] = json!(stage.path)
        }
        Ok(plan)
    }
}
fn spawn_helper(work: &Path, stage: Option<&Stage>) -> Result<Child, String> {
    let helper = work.join("toolbox-update.exe");
    let source = match stage {
        Some(stage) => stage.path.join("payload").join(SERVICE),
        None => std::env::current_exe().map_err(|e| e.to_string())?,
    };
    let copy = || -> io::Result<()> {
        let mut out = File::create_new(&helper)?;
        io::copy(&mut File::open(&source)?, &mut out)?;
        out.sync_all()
    };
    copy().map_err(|_| "无法复制 Windows 更新助手")?;
    if let Some(stage) = stage {
        let mut hash = Sha256::new();
        io::copy(
            &mut File::open(&helper).map_err(|e| e.to_string())?,
            &mut hash,
        )
        .map_err(|e| e.to_string())?;
        if format!("{:x}", hash.finalize()) != stage.helper_hash {
            return Err("增量更新助手校验失败".into());
        }
    }
    let log = File::create_new(work.join("helper.log")).map_err(|e| e.to_string())?;
    Command::new(helper)
        .arg("--windows-update-helper")
        .arg(work.join("plan.json"))
        .current_dir(work)
        .creation_flags(0x08000000 | 0x200)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(log)
        .spawn()
        .map_err(|e| format!("无法启动 Windows 更新助手：{e}"))
}
fn wait_ready(work: &Path, child: &mut Child, cancel: &AtomicBool) -> Result<(), String> {
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        cancelled(cancel)?;
        if child.try_wait().map_err(|e| e.to_string())?.is_some() {
            return Err("更新助手未完成进程和目录校验，未替换程序".into());
        }
        if read_json(&work.join("status.json"), MAX_INFO).is_some_and(|s| s["state"] == "ready") {
            return Ok(());
        }
        thread::sleep(Duration::from_millis(20))
    }
    Err("更新助手准备超时，未替换程序".into())
}
fn decide(work: &Path, token: &Value, child: &mut Child, control: &Controls) -> Result<(), String> {
    let decision = work.join("decision.json");
    let result = (|| {
        wait_ready(work, child, &control.cancel)?;
        if !crate::send(json!({"kind":"ready","decision":decision})) {
            return Err("更新交接已断开".into());
        }
        control.receive("commit")?;
        wait_ready(work, child, &control.cancel)?;
        save(&decision, &json!({"action":"commit","token":token}))?;
        Ok(())
    })();
    if result.is_err() && child.try_wait().map_err(|e| e.to_string())?.is_none() {
        save(&decision, &json!({"action":"abort","token":token}))?;
        let deadline = Instant::now() + Duration::from_secs(5);
        while child.try_wait().map_err(|e| e.to_string())?.is_none() {
            if Instant::now() > deadline {
                return Err("安装助手尚未确认取消".into());
            }
            thread::sleep(Duration::from_millis(20))
        }
    }
    result
}

#[cfg(test)]
#[test]
fn only_explicit_commit_after_ready_transfers_ownership() {
    // Disposable observer reads the decision. It cannot execute an installer.
    let python = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../.venv/Scripts/python.exe");
    for (message, expected) in [
        (Some("commit"), "commit"),
        (Some("reserved"), "abort"),
        (None, "abort"),
    ] {
        let work = tempfile::tempdir().unwrap();
        let (send, input) = mpsc::channel();
        if let Some(kind) = message {
            send.send(json!({"kind":kind})).unwrap()
        }
        drop(send);
        let control = Controls {
            input,
            cancel: Arc::new(AtomicBool::new(false)),
        };
        let mut observer = Command::new(if python.is_file() {
            python.as_path()
        } else {
            Path::new("python.exe")
        })
        .current_dir(work.path())
        .args([
            "-I",
            "-B",
            "-c",
            r#"
import time, pathlib, json
pathlib.Path('status.json').write_text('{"state":"ready"}')
for i in range(300):
    if pathlib.Path('decision.json').exists():
        assert json.loads(pathlib.Path('decision.json').read_bytes())['token']=='test-token'
        break
    time.sleep(.01)
else: raise AssertionError('missing decision')
"#,
        ])
        .creation_flags(0x08000000)
        .spawn()
        .unwrap();
        let result = decide(work.path(), &json!("test-token"), &mut observer, &control);
        assert!(observer.wait().unwrap().success());
        assert_eq!(result.is_ok(), expected == "commit");
        assert_eq!(
            read_json(&work.path().join("decision.json"), MAX_INFO).unwrap()["action"],
            expected
        );
    }
}

pub(super) fn worker(
    root: &Path,
    home: &Path,
    current: &str,
    version: &str,
) -> Result<Value, String> {
    let host = std::env::var("TOOLBOX_HOST_PID")
        .ok()
        .and_then(|s| s.parse::<u32>().ok())
        .filter(|v| *v > 0)
        .ok_or("更新宿主无效")?;
    windows_delta::plain(root)?;
    windows_delta::plain(home)?;
    let (root, home) = (absolute(root), absolute(home));
    if number(version)? <= number(current)?
        || home.starts_with(&root)
        || root.starts_with(&home)
        || !root.join("electricity-toolbox.exe").is_file()
        || !root.join("uninstall.exe").is_file()
        || !read_json(&root.join("payload/manifest.json"), 32 << 20)
            .is_some_and(|v| v["version"] == current)
    {
        return Err("请通过正式安装的桌面应用执行更新".into());
    }
    let work = tempfile::Builder::new()
        .prefix(cache::PREFIX)
        .tempdir()
        .map_err(|e| e.to_string())?;
    let control = Controls::start();
    let cancel = &control.cancel;
    if !crate::send(json!({"kind":"progress","phase":"正在确认发布版本","fraction":0})) {
        return Err("更新交接已断开".into());
    }
    let cache = cache::directory(&home);
    if let Some(dir) = &cache {
        cache::prune(dir, MAX_FILE)
    }
    let result = (|| {
        let net = Network::new(current)?;
        let attempt = Attempt {
            files: Downloads {
                net: &net,
                work: work.path(),
                cache,
                cancel,
            },
            current,
            root: &root,
            home: &home,
        };
        let mut package = run(cancel, attempt.package(version, progress(cancel)))?;
        cancelled(cancel)?;
        let mode = if package.stage.is_some() {
            "delta"
        } else {
            "full"
        };
        if !crate::send(json!({"kind":"reserve","mode":mode,"fallback":package.reason})) {
            return Err("更新交接已断开".into());
        }
        let msg = control.receive("reserved")?;
        let plan = attempt.plan(&package, host, &msg["ping"], version)?;
        save(&work.path().join("plan.json"), &plan)?;
        cancelled(cancel)?;
        let mut child = spawn_helper(work.path(), package.stage.as_ref())?;
        decide(work.path(), &plan["token"], &mut child, &control)?;
        if let Some(stage) = &mut package.stage {
            stage.hand_off()
        }
        let _ = work.keep();
        Ok(json!({"kind":"committed"}))
    })();
    match result {
        Err(_) if cancel.load(Ordering::Acquire) => Ok(json!({"kind":"cancelled"})),
        other => other,
    }
}
