//! Windows checks, verified downloads and handoff to the detached update helper.
mod cache;
mod html;
mod http;
mod install;
pub(crate) mod release;
#[cfg(test)]
mod tests;
use cache::{read_json, Downloads};
use http::Network;
use release::*;
use serde_json::{json, Value};
use std::{
    future::Future,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    thread,
    time::Duration,
};

pub(crate) fn cancelled(cancel: &AtomicBool) -> Result<(), String> {
    if cancel.load(Ordering::Acquire) {
        Err("已取消更新".into())
    } else {
        Ok(())
    }
}

// Poll cancellation even while waiting for headers or a stalled body.
fn run<T>(cancel: &AtomicBool, task: impl Future<Output = Result<T, String>>) -> Result<T, String> {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|_| "无法初始化更新服务")?;
    let result = runtime.block_on(async {
        let mut task = std::pin::pin!(task);
        loop {
            cancelled(cancel)?;
            if let Ok(value) = tokio::time::timeout(Duration::from_millis(100), &mut task).await {
                return value;
            }
        }
    });
    runtime.shutdown_background();
    result
}

#[derive(Default, Clone)]
pub(crate) struct Checks(Arc<Mutex<Status>>);
#[derive(Default)]
struct Status {
    checking: bool,
    error: Option<String>,
    release: Option<Release>,
}
impl Checks {
    pub fn status(&self) -> Value {
        let state = self.0.lock().unwrap();
        json!({"checking":state.checking,"error":state.error,"release":state.release})
    }
    pub fn check(&self, current: String) -> Result<Value, String> {
        self.start(move || {
            run(&AtomicBool::new(false), async {
                Network::new(&current)?.check(&current).await
            })
        })
    }
    fn start(
        &self,
        job: impl FnOnce() -> Result<Option<Release>, String> + Send + 'static,
    ) -> Result<Value, String> {
        let mut state = self.0.lock().unwrap();
        if state.checking {
            return Ok(json!(true));
        }
        *state = Status {
            checking: true,
            ..Default::default()
        };
        let shared = self.0.clone();
        if thread::Builder::new()
            .name("release-check".into())
            .spawn(move || {
                let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(job))
                    .unwrap_or_else(|_| Err("更新检查失败".into()));
                let mut state = shared.lock().unwrap();
                match result {
                    Ok(release) => state.release = release,
                    Err(error) => state.error = Some(crate::redact(&error)),
                }
                state.checking = false;
            })
            .is_err()
        {
            state.checking = false;
            state.error = Some("无法启动更新检查".into());
            return Err("无法启动更新检查".into());
        }
        Ok(json!(true))
    }
}

struct Attempt<'a> {
    files: Downloads<'a>,
    current: &'a str,
    root: &'a Path,
    home: &'a Path,
}

struct Downloaded {
    release: Release,
    patches: Vec<Patch>,
    fallback: Option<String>,
}

impl Attempt<'_> {
    async fn delta(
        &self,
        release: &Release,
        index: &Asset,
        progress: &mut impl FnMut(&str, f64),
    ) -> Result<Vec<Patch>, String> {
        let target = release.version.trim_start_matches('v');
        if let Some(status) = read_json(&self.home.join("state/windows-update.json"), MAX_INFO) {
            if status["state"] == "failed"
                && status["mode"] == "delta"
                && status["version"] == target
            {
                return Err(crate::redact(
                    status["error"].as_str().unwrap_or("上次增量更新未完成"),
                )
                .chars()
                .take(500)
                .collect());
            }
        }
        if !read_json(&self.root.join("payload/manifest.json"), 32 << 20)
            .is_some_and(|m| m["version"] == self.current)
        {
            return Err("当前 Windows 安装版本不匹配".into());
        }
        progress("读取增量更新索引", 0.);
        let path = self.files.fetch(index, |_| {}).await?;
        let data = read_json(&path, MAX_INFO).ok_or("增量索引不是有效的 JSON")?;
        let patches = route(
            &data,
            self.current,
            target,
            release.asset.size.saturating_sub(index.size),
        )?;
        let total = patches.iter().map(|e| e.file.size).sum::<u64>();
        let mut done = 0;
        for patch in &patches {
            self.files
                .fetch(&patch.file, |n| {
                    progress("下载增量补丁", 0.7 * (done + n) as f64 / total as f64)
                })
                .await?;
            done += patch.file.size;
        }
        Ok(patches)
    }
    async fn download(
        &self,
        expected: &str,
        full: bool,
        progress: impl FnMut(&str, f64),
    ) -> Result<Value, String> {
        let Downloaded {
            release,
            patches,
            fallback,
        } = self.fetch(expected, full, progress).await?;
        Ok(json!({"kind":"downloaded","release":release,"patches":patches,"fallback":fallback}))
    }
    async fn fetch(
        &self,
        expected: &str,
        full: bool,
        mut progress: impl FnMut(&str, f64),
    ) -> Result<Downloaded, String> {
        let release = self
            .files
            .net
            .check(self.current)
            .await?
            .filter(|r| r.version == expected)
            .ok_or("可用更新已变化，请重新检查。")?;
        let mut fallback = None;
        let mut patches = vec![];
        if let Some(index) = release.update_asset.as_ref().filter(|_| !full) {
            match self.delta(&release, index, &mut progress).await {
                Ok(route) => patches = route,
                Err(e) => {
                    cancelled(self.files.cancel)?;
                    fallback = Some(e);
                }
            }
        }
        if patches.is_empty() {
            cancelled(self.files.cancel)?;
            progress("下载完整安装包", 0.);
            let asset = &release.asset;
            self.files
                .fetch(asset, |n| {
                    progress("下载完整安装包", n as f64 / asset.size as f64)
                })
                .await?;
        }
        cancelled(self.files.cancel)?;
        Ok(Downloaded {
            release,
            patches,
            fallback,
        })
    }
}

const RECOVERY_INSTALLING_POLL_ATTEMPTS: usize = 150;
const RECOVERY_INSTALLING_POLL_INTERVAL: Duration = Duration::from_millis(200);

fn recovery(home: &Path, current: &str) -> Value {
    recovery_with_poll(
        home,
        current,
        RECOVERY_INSTALLING_POLL_ATTEMPTS,
        RECOVERY_INSTALLING_POLL_INTERVAL,
    )
}

fn recovery_with_poll(
    home: &Path,
    current: &str,
    max_attempts: usize,
    interval: Duration,
) -> Value {
    if let Some(dir) = cache::directory(home) {
        cache::prune(&dir, MAX_FILE);
    }
    let path = home.join("state/windows-update.json");
    let mut error = None;
    for _ in 0..max_attempts {
        let Some(mut state) = read_json(&path, MAX_INFO) else {
            break;
        };
        if state["state"] == "installing" {
            thread::sleep(interval);
            continue;
        }
        if state["state"] == "failed" && state["notified"] != true {
            state["notified"] = json!(true);
            if state["version"]
                .as_str()
                .and_then(|s| number(s).ok())
                .is_some_and(|v| number(current).is_ok_and(|c| v <= c))
            {
                state["superseded_by"] = json!(current);
            } else {
                error = Some(crate::redact(
                    state["error"]
                        .as_str()
                        .unwrap_or("上次 Windows 更新未完成，请重试。"),
                ));
            }
            let _ = crate::service_config::save(&path, &state);
        }
        cache::cleanup(home, &std::env::temp_dir(), &state);
        break;
    }
    json!({"kind":"recovery","error":error})
}

pub(crate) fn command(args: &[String]) -> Result<Value, String> {
    let dir = |key| {
        std::env::var_os(key)
            .map(PathBuf::from)
            .filter(|p| p.is_absolute())
            .ok_or("Windows 更新目录无效")
    };
    let home = dir("TOOLBOX_APP_HOME")?;
    let current = env!("CARGO_PKG_VERSION");
    if args == ["--windows-update-status"] {
        return Ok(recovery(&home, current));
    }
    if let [op, version] = args {
        if op == "--windows-update-install"
            && std::env::var("TOOLBOX_INSTALLED").as_deref() == Ok("1")
        {
            return install::worker(&dir("TOOLBOX_INSTALL_ROOT")?, &home, current, version);
        }
    }
    let [_, version, work, mode] = args else {
        return Err("更新参数无效".into());
    };
    let work = Path::new(work);
    let root = dir("TOOLBOX_INSTALL_ROOT")?;
    if std::env::var("TOOLBOX_INSTALLED").as_deref() != Ok("1")
        || !matches!(mode.as_str(), "auto" | "full")
        || !cache::owned_temp(work, &std::env::temp_dir())
        || !std::fs::read_dir(work).is_ok_and(|mut d| d.next().is_none())
    {
        return Err("Windows 更新下载目录或安装状态无效".into());
    }
    number(version)?;
    let cancel = Arc::new(AtomicBool::new(false));
    let stop = cancel.clone();
    thread::spawn(move || {
        // Either a control line or EOF means the parent abandoned this download.
        let _ = std::io::stdin().read_line(&mut String::new());
        stop.store(true, Ordering::Release);
    });
    let cache = cache::directory(&home);
    if let Some(folder) = &cache {
        cache::prune(folder, MAX_FILE);
    }
    run(&cancel, async {
        let net = Network::new(current)?;
        let attempt = Attempt {
            files: Downloads {
                net: &net,
                work,
                cache,
                cancel: &cancel,
            },
            current,
            root: &root,
            home: &home,
        };
        attempt
            .download(version, mode == "full", progress(&cancel))
            .await
    })
}

fn progress(cancel: &AtomicBool) -> impl FnMut(&str, f64) + '_ {
    let mut last = std::time::Instant::now();
    move |phase, fraction| {
        if fraction == 0. || fraction >= 1. || last.elapsed() >= Duration::from_millis(250) {
            last = std::time::Instant::now();
            if !crate::send(json!({"kind":"progress","phase":phase,"fraction":fraction})) {
                cancel.store(true, Ordering::Release);
            }
        }
    }
}
