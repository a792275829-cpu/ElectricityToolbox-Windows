//! Data-root preferences. Never copy credentials into RPC results.
use super::{new_id, Config};
use chrono::Local;
use serde_json::{json, Value};
use std::{
    fs,
    path::{Path, PathBuf},
};

pub fn home() -> PathBuf {
    std::env::var_os("USERPROFILE")
        .map(PathBuf::from)
        .or_else(std::env::home_dir)
        .unwrap_or_default()
}
pub fn expand(s: &str) -> PathBuf {
    let p = Path::new(s);
    p.strip_prefix("~")
        .map(|v| home().join(v))
        .unwrap_or_else(|_| p.to_owned())
}
pub fn resolve(cfg: &Config, path: &Path) -> PathBuf {
    let full = cfg.workspace.join(path);
    absolute(&full)
}
pub fn absolute(path: &Path) -> PathBuf {
    let full = std::path::absolute(path).unwrap_or_else(|_| path.to_owned());
    // Resolve existing ancestors as well as paths that will be created later.
    for parent in full.ancestors() {
        if let Ok(real) = fs::canonicalize(parent) {
            let raw = real.to_string_lossy();
            let plain = if let Some(net) = raw.strip_prefix(r"\\?\UNC\") {
                format!(r"\\{net}")
            } else {
                raw.trim_start_matches(r"\\?\").to_owned()
            };
            let mut result = PathBuf::from(plain);
            for c in full.strip_prefix(parent).unwrap().components() {
                match c {
                    std::path::Component::ParentDir => {
                        result.pop();
                    }
                    std::path::Component::Normal(v) => result.push(v),
                    _ => {}
                }
            }
            return result;
        }
    }
    full
}
pub fn new_log(cfg: &Config) -> Result<Value, String> {
    use sha2::{Digest, Sha256};
    let dir = cfg.data_root().join("logs").join("runs");
    fs::create_dir_all(&dir).map_err(|_| "无法创建日志目录")?;
    // Keep the Python run-log basename contract: YYYYMMDD_HHMMSS_XXXXXXXX.log.
    let suffix = format!("{:x}", Sha256::digest(new_id().as_bytes()));
    let current = dir.join(format!(
        "{}_{}.log",
        Local::now().format("%Y%m%d_%H%M%S"),
        &suffix[..8]
    ));
    fs::File::create_new(&current).map_err(|_| "无法创建任务日志")?;
    Ok(json!(current))
}
