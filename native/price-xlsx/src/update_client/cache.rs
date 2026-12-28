use super::{cancelled, http::Network, release::*};
use crate::windows_delta::plain;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    collections::HashSet,
    fs::{self, File},
    io::{Read, Write},
    path::{Path, PathBuf},
    sync::atomic::AtomicBool,
    time::Duration,
};
use tempfile::NamedTempFile;

const TTL: Duration = Duration::from_secs(7 * 86400);
const CAP: usize = 64;
pub(super) const PREFIX: &str = "ElectricityToolboxWindowsUpdate-";

pub(super) fn directory(home: &Path) -> Option<PathBuf> {
    let state = home.join("state");
    let folder = state.join("windows-update-assets");
    for dir in [&state, &folder] {
        if !dir.exists() {
            fs::create_dir(dir).ok()?;
        }
        if !plain(dir).ok()?.is_dir() {
            return None;
        }
    }
    Some(folder)
}

pub(super) fn prune(folder: &Path, limit: u64) {
    let Ok(entries) = fs::read_dir(folder) else {
        return;
    };
    let mut files = Vec::new();
    for entry in entries.flatten() {
        let path = entry.path();
        let Some(name) = path.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        let Some(hash) = name.strip_suffix(".bin") else {
            continue;
        };
        if hash.len() != 64 || !hash.bytes().all(|b| b.is_ascii_hexdigit()) {
            continue;
        }
        let Ok(info) = plain(&path) else { continue };
        if !info.is_file() {
            continue;
        }
        let Ok(time) = info.modified() else { continue };
        files.push((time, path, info.len()));
    }
    files.sort_unstable_by(|a, b| b.0.cmp(&a.0));
    let mut remaining = limit;
    for (i, (modified, path, size)) in files.into_iter().enumerate() {
        if i >= CAP || size > remaining || !modified.elapsed().is_ok_and(|age| age < TTL) {
            let _ = fs::remove_file(path);
        } else {
            remaining -= size;
        }
    }
}

// Copy into a private file, never hard-link an installer or patch to mutable cache data.
pub(super) fn copy_verified(
    source: &Path,
    asset: &Asset,
    mut dest: Option<&mut File>,
    cancel: &AtomicBool,
) -> Result<(), String> {
    let invalid = "更新文件大小或 SHA-256 校验失败";
    let meta = plain(source)?;
    if !meta.is_file() || meta.len() != asset.size {
        return Err(invalid.into());
    }
    let mut reader = File::open(source).map_err(|_| "无法读取更新文件")?;
    let mut buffer = vec![0; 256 * 1024];
    let mut hash = Sha256::new();
    let mut size = 0;
    loop {
        cancelled(cancel)?;
        let n = reader.read(&mut buffer).map_err(|_| "读取更新文件失败")?;
        if n == 0 {
            break;
        }
        size += n as u64;
        if size > asset.size {
            return Err(invalid.into());
        }
        hash.update(&buffer[..n]);
        if let Some(ref mut out) = dest {
            out.write_all(&buffer[..n])
                .map_err(|_| "写入更新文件失败")?;
        }
    }
    if size != asset.size || format!("{:x}", hash.finalize()) != asset.hash() {
        return Err(invalid.into());
    }
    Ok(())
}

pub(super) struct Downloads<'a> {
    pub net: &'a Network,
    pub work: &'a Path,
    pub cache: Option<PathBuf>,
    pub cancel: &'a AtomicBool,
}
impl Downloads<'_> {
    pub async fn fetch(
        &self,
        asset: &Asset,
        mut progress: impl FnMut(u64),
    ) -> Result<PathBuf, String> {
        cancelled(self.cancel)?;
        let file = self.work.join(&asset.name);
        let cache = self
            .cache
            .as_ref()
            .map(|dir| dir.join(format!("{}.bin", asset.hash())));
        let mut temp = NamedTempFile::new_in(self.work).map_err(|_| "无法创建下载临时文件")?;
        let mut hit = false;
        if let Some(path) = cache
            .as_ref()
            .filter(|p| plain(p).is_ok_and(|m| m.is_file()))
        {
            hit = copy_verified(path, asset, Some(temp.as_file_mut()), self.cancel).is_ok();
            cancelled(self.cancel)?;
            if !hit {
                let _ = fs::remove_file(path);
            }
        }
        if !hit {
            tokio::time::timeout(
                Duration::from_secs(1800),
                self.net.stream(temp.as_file_mut(), asset, &mut progress),
            )
            .await
            .map_err(|_| "下载超时，请重试")??;
            // Re-read the actual bytes. A cache write failure must not prevent installation.
            let mut saved = self
                .cache
                .as_ref()
                .and_then(|dir| NamedTempFile::new_in(dir).ok());
            if let Err(err) = copy_verified(
                temp.path(),
                asset,
                saved.as_mut().map(|v| v.as_file_mut()),
                self.cancel,
            ) {
                if saved.is_none() {
                    return Err(err);
                }
                saved = None;
                copy_verified(temp.path(), asset, None, self.cancel)?;
            }
            if let (Some(saved), Some(path)) = (saved, cache) {
                let _ = saved.persist_noclobber(path);
                if let Some(dir) = &self.cache {
                    prune(dir, MAX_FILE);
                }
            }
        }
        cancelled(self.cancel)?;
        temp.persist_noclobber(&file)
            .map_err(|_| "无法保存已校验的更新文件")?;
        progress(asset.size);
        Ok(file)
    }
}

pub(super) fn owned_temp(path: &Path, temp: &Path) -> bool {
    path.is_absolute()
        && path
            .file_name()
            .and_then(|s| s.to_str())
            .is_some_and(|name| name.starts_with(PREFIX))
        && plain(path).is_ok_and(|m| m.is_dir())
        && temp
            .canonicalize()
            .is_ok_and(|base| path.canonicalize().is_ok_and(|p| p.parent() == Some(&base)))
}

pub(super) fn read_json(path: &Path, max: u64) -> Option<Value> {
    let meta = plain(path).ok()?;
    if !meta.is_file() || meta.len() > max {
        return None;
    }
    serde_json::from_slice(&fs::read(path).ok()?).ok()
}

// Delete only a successful, directly owned temporary transaction. Never recurse.
pub(super) fn cleanup(home: &Path, temp: &Path, state: &Value) -> Option<()> {
    if state["state"] != "succeeded" {
        return None;
    }
    let cache = Path::new(state["cache"].as_str()?);
    if !owned_temp(cache, temp) {
        return None;
    }
    let version = state["version"].as_str()?;
    number(version).ok()?;
    let plan = read_json(&cache.join("plan.json"), MAX_INFO)?;
    if plan["version"] != version
        || Path::new(plan["app_home"].as_str()?).canonicalize().ok()? != home.canonicalize().ok()?
    {
        return None;
    }
    let mut names: HashSet<String> = [
        "toolbox-update.exe",
        "helper.log",
        "plan.json",
        "decision.json",
        "status.json",
        "uninstall-registry.reg",
        "plan.tmp",
        "decision.tmp",
        "status.tmp",
        INDEX,
        "delta-plan.json",
    ]
    .into_iter()
    .map(String::from)
    .collect();
    names.insert(installer(version));
    if let Some(index) = read_json(&cache.join(INDEX), MAX_INFO) {
        for edge in index["patches"].as_array()? {
            names.insert(patch_name(edge["base"].as_str()?, edge["target"].as_str()?));
        }
    }
    let mut paths = vec![];
    for entry in fs::read_dir(cache).ok()? {
        let entry = entry.ok()?;
        if !names.contains(entry.file_name().to_str()?) || !plain(&entry.path()).ok()?.is_file() {
            return None;
        }
        paths.push(entry.path());
    }
    paths.sort_by_key(|p| match p.file_name()?.to_str()? {
        "toolbox-update.exe" => Some(0),
        "plan.json" => Some(2),
        _ => Some(1),
    });
    for path in paths {
        for i in 0..50 {
            match fs::remove_file(&path) {
                Ok(()) => break,
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => break,
                Err(_) if i < 49 => std::thread::sleep(Duration::from_millis(100)),
                Err(_) => return None,
            }
        }
    }
    fs::remove_dir(cache).ok()
}
