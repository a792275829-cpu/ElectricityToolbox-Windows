//! Installed GPUI bootstrap. Runs from payload/app before the workspace service starts.
mod layout;
use crate::windows_delta::{collision_key, valid_name};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet, HashSet},
    fs::{self, File, OpenOptions},
    io::{self, Error, Read, Result, Write},
    os::windows::{fs::MetadataExt, io::AsRawHandle},
    path::{Path, PathBuf},
};
use tempfile::NamedTempFile;
use windows_sys::Win32::Storage::FileSystem::{
    FileBasicInfo, FileIdInfo, GetFileInformationByHandleEx, FILE_BASIC_INFO, FILE_ID_INFO,
};

type Files = BTreeMap<String, String>;

const STARTUP_LOG_MAX_BYTES: u64 = 512 * 1024;

pub(crate) fn plain_path(path: &Path) -> PathBuf {
    let text = path.to_string_lossy();
    if let Some(unc) = text.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{unc}"))
    } else if let Some(stripped) = text.strip_prefix(r"\\?\") {
        PathBuf::from(stripped)
    } else {
        path.to_path_buf()
    }
}

pub(crate) fn append_startup_log(home: &Path, level: &str, source: &str, message: &str) {
    let _ = (|| -> Result<()> {
        let dir = home.join("logs");
        fs::create_dir_all(&dir)?;
        let log_path = dir.join("desktop-startup.log");
        if fs::metadata(&log_path)
            .map(|m| m.len() >= STARTUP_LOG_MAX_BYTES)
            .unwrap_or(false)
        {
            let rotated = dir.join("desktop-startup.log.1");
            let _ = fs::remove_file(&rotated);
            let _ = fs::rename(&log_path, &rotated);
        }
        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&log_path)?;
        let timestamp = chrono::Local::now().format("%Y-%m-%d %H:%M:%S%.3f");
        let clean = crate::redact(message).replace(['\r', '\n'], " ");
        writeln!(file, "[{timestamp}] [{level}] [{source}] {clean}")?;
        Ok(())
    })();
}

fn metadata(path: &Path) -> Result<Option<fs::Metadata>> {
    match fs::symlink_metadata(path) {
        Ok(m) if m.file_attributes() & 0x400 != 0 => Err(Error::other("工作区路径包含重解析点")),
        Ok(m) => Ok(Some(m)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}
fn safe(root: &Path, name: &str) -> Result<PathBuf> {
    if !valid_name(name) {
        return Err(Error::other("工作区包含无效相对路径"));
    }
    let mut path = root.to_owned();
    for part in name.split('/') {
        path.push(part);
        metadata(&path)?;
    }
    Ok(path)
}
fn safe_cached(root: &Path, name: &str, verified_dirs: &mut HashSet<PathBuf>) -> Result<PathBuf> {
    if !valid_name(name) {
        return Err(Error::other("工作区包含无效相对路径"));
    }
    let mut path = root.to_owned();
    let mut parts = name.split('/').peekable();
    while let Some(part) = parts.next() {
        path.push(part);
        let is_leaf = parts.peek().is_none();
        if !is_leaf && verified_dirs.contains(&path) {
            continue;
        }
        let info = metadata(&path)?;
        if !is_leaf && info.is_some_and(|m| m.is_dir()) {
            verified_dirs.insert(path.clone());
        }
    }
    Ok(path)
}
fn read(path: &Path) -> Result<Value> {
    Ok(serde_json::from_slice(&fs::read(path)?)?)
}
fn save(path: &Path, value: &Value) -> Result<()> {
    crate::service_config::save(path, value).map_err(Error::other)?;
    Ok(())
}
fn copy(source: &Path, target: &Path, replace: bool, expected: Option<&str>) -> Result<()> {
    copy_with_options(source, target, replace, expected, true).map(|_| ())
}
fn copy_with_options(
    source: &Path,
    target: &Path,
    replace: bool,
    expected: Option<&str>,
    sync: bool,
) -> Result<u64> {
    let parent = target
        .parent()
        .ok_or_else(|| Error::other("无效目标路径"))?;
    fs::create_dir_all(parent)?;
    let mut reader = File::open(source)?;
    let mut tmp = NamedTempFile::new_in(parent)?;
    let mut hash = expected.map(|_| Sha256::new());
    let mut buf = [0u8; 64 * 1024];
    let mut written = 0u64;
    loop {
        let count = reader.read(&mut buf)?;
        if count == 0 {
            break;
        }
        if let Some(digest) = &mut hash {
            digest.update(&buf[..count]);
        }
        tmp.write_all(&buf[..count])?;
        written += count as u64;
    }
    if let (Some(expected), Some(digest)) = (expected, hash) {
        if format!("{:x}", digest.finalize()) != expected {
            return Err(Error::other("工作区文件复制校验失败"));
        }
    }
    if sync {
        tmp.as_file().sync_all()?;
    }
    if replace {
        tmp.persist(target)?;
    } else {
        tmp.persist_noclobber(target)?;
    }
    Ok(written)
}
fn digest(file: &mut File) -> Result<String> {
    let mut hash = Sha256::new();
    io::copy(file, &mut hash)?;
    Ok(format!("{:x}", hash.finalize()))
}

// ChangeTime detects same-size edits even when the usual modified timestamp is restored.
// Use our own signature shape so a prior Python signature always triggers one full read.
pub(crate) fn signature(file: &File) -> Option<Value> {
    let mut info = FILE_BASIC_INFO::default();
    let mut id = FILE_ID_INFO::default();
    let handle = file.as_raw_handle();
    // SAFETY: both buffers match the supplied Win32 class and size; file remains open.
    unsafe {
        if GetFileInformationByHandleEx(
            handle,
            FileBasicInfo,
            (&mut info as *mut FILE_BASIC_INFO).cast(),
            size_of::<FILE_BASIC_INFO>() as u32,
        ) == 0
            || GetFileInformationByHandleEx(
                handle,
                FileIdInfo,
                (&mut id as *mut FILE_ID_INFO).cast(),
                size_of::<FILE_ID_INFO>() as u32,
            ) == 0
        {
            return None;
        }
    }
    if info.ChangeTime == 0 || id.FileId.Identifier == [0; 16] {
        return None;
    }
    Some(json!([
        id.VolumeSerialNumber,
        id.FileId.Identifier,
        file.metadata().ok()?.len(),
        info.LastWriteTime,
        info.ChangeTime
    ]))
}
fn inspect(path: &Path, known: Option<&String>, cached: &Value) -> Result<(String, Option<Value>)> {
    let mut f = File::open(path)?;
    let sig = signature(&f);
    if let Some(hash) = known.filter(|_| sig.as_ref() == Some(cached)) {
        return Ok((hash.clone(), sig));
    }
    let hash = digest(&mut f)?;
    if sig != signature(&f) {
        return Err(Error::other("检查期间工作区文件发生变化，请重试"));
    }
    Ok((hash, sig))
}
fn files(value: &Value) -> Result<Files> {
    let items: Files = serde_json::from_value(value.clone())?;
    let mut keys = HashSet::new();
    for (name, hash) in &items {
        if !valid_name(name)
            || !keys.insert(collision_key(name).map_err(Error::other)?)
            || hash.len() != 64
            || !hash.bytes().all(|b| b.is_ascii_hexdigit())
        {
            return Err(Error::other("文件清单包含非法、重复路径或错误摘要"));
        }
    }
    Ok(items)
}
fn verify(source: &Path, expected: &str) -> Result<()> {
    if digest(&mut File::open(source)?)? != expected {
        return Err(Error::other("安装载荷校验失败，请重新安装"));
    }
    Ok(())
}

struct Change {
    name: String,
    target: PathBuf,
    original: Option<String>,
    original_sig: Option<Value>,
    replacement: Option<PathBuf>,
}
fn install(payload: &Path, home: &Path, mut manifest: Value) -> Result<()> {
    let build = manifest["build"]
        .as_str()
        .filter(|v| !v.is_empty() && v.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-'))
        .ok_or_else(|| Error::other("安装构建标识无效"))?
        .to_owned();
    let state = safe(home, "state/installed.json")?;
    let previous = if state.try_exists()? {
        read(&state)?
    } else {
        json!({"files":{}})
    };
    let mut old = files(&previous["files"])?;
    let new = files(&manifest["files"])?;
    // A case-only rename must not schedule removal of the same Windows file
    // that we just verified under its new spelling.
    let renamed: BTreeMap<_, _> = new
        .keys()
        .filter(|n| !old.contains_key(*n))
        .map(|n| (n.to_uppercase(), n.clone()))
        .collect();
    if !renamed.is_empty() {
        old = old
            .into_iter()
            .map(|(n, hash)| {
                let key = renamed.get(&n.to_uppercase()).cloned().unwrap_or(n);
                (key, hash)
            })
            .collect();
    }
    let defaults = files(&manifest["default_hashes"])?;
    let list: Vec<String> = serde_json::from_value(manifest["defaults"].clone())?;
    if list.iter().collect::<BTreeSet<_>>() != defaults.keys().collect()
        || list.len() != defaults.len()
    {
        return Err(Error::other("默认资源清单不一致"));
    }
    let app = safe(home, "app")?;
    let source = safe(payload, "app")?;
    let mut app_dirs = HashSet::new();
    let mut source_dirs = HashSet::new();
    let mut backup_dirs = HashSet::new();
    let mut signatures = json!({});
    let mut changes = Vec::new();
    let mut conflict = false;
    for name in old.keys().chain(new.keys()).collect::<BTreeSet<_>>() {
        let target = safe_cached(&app, name, &mut app_dirs)?;
        let expected = new.get(name);
        let (original, original_sig) = if target.try_exists()? {
            let (hash, sig) = inspect(&target, old.get(name), &previous["file_signatures"][name])?;
            if Some(&hash) == expected {
                if let Some(sig) = sig {
                    signatures[name] = sig
                }
                continue;
            }
            conflict |= Some(&hash) != old.get(name);
            (Some(hash), sig)
        } else if expected.is_none() {
            continue;
        } else {
            (None, None)
        };
        let replacement = if let Some(hash) = expected {
            let path = safe_cached(&source, name, &mut source_dirs)?;
            verify(&path, hash)?;
            Some(path)
        } else {
            None
        };
        changes.push(Change {
            name: name.clone(),
            target,
            original,
            original_sig,
            replacement,
        });
    }
    let mut seeds = Vec::new();
    for (name, hash) in &defaults {
        let target = safe(home, &format!("data/{name}"))?;
        if !target.try_exists()? || previous["build"] != build {
            let src = safe(payload, &format!("defaults/{name}"))?;
            verify(&src, hash)?;
            if !target.try_exists()? {
                seeds.push((src, target, hash))
            }
        }
    }
    if changes.is_empty()
        && seeds.is_empty()
        && previous["build"] == build
        && previous["file_signatures"] == signatures
    {
        return Ok(());
    }
    let prefix = &build[..build.len().min(16)];
    let suffix = if conflict { "local-edits" } else { "originals" };
    let backup = safe(
        home,
        &format!(
            "backups/source-updates/{prefix}-{suffix}-{}",
            uuid::Uuid::new_v4()
        ),
    )?;
    // All originals must be safely backed up before the first replacement.
    for change in &changes {
        if let Some(hash) = &change.original {
            copy_with_options(
                &change.target,
                &safe_cached(&backup, &change.name, &mut backup_dirs)?,
                false,
                Some(hash),
                false,
            )?;
        }
    }
    let mut done = 0;
    let result = (|| -> Result<()> {
        for change in &changes {
            let name = &change.name;
            let target = safe_cached(&app, name, &mut app_dirs)?;
            if let Some(hash) = &change.original {
                let unchanged = change.original_sig.as_ref().is_some_and(|expected_sig| {
                    File::open(&target)
                        .ok()
                        .and_then(|file| signature(&file))
                        .as_ref()
                        == Some(expected_sig)
                });
                if !unchanged {
                    verify(&target, hash)?;
                }
            }
            let written = if let Some(src) = &change.replacement {
                Some(copy_with_options(
                    src,
                    &target,
                    change.original.is_some(),
                    Some(&new[name]),
                    false,
                )?)
            } else {
                fs::remove_file(&target)?;
                None
            };
            done += 1;
            if let Some(expected_len) = written {
                let file = File::open(&target)?;
                let sig = if file.metadata()?.len() == expected_len {
                    signature(&file)
                } else {
                    None
                };
                if let Some(sig) = sig {
                    signatures[name] = sig;
                } else {
                    drop(file);
                    let (hash, sig) = inspect(&target, None, &Value::Null)?;
                    if hash != new[name] {
                        return Err(Error::other("同步后校验失败"));
                    }
                    if let Some(sig) = sig {
                        signatures[name] = sig;
                    }
                }
            }
        }
        // User data is create-only, including when retrying an interrupted upgrade.
        for (src, target, hash) in seeds {
            copy_with_options(&src, &target, false, Some(hash), true)?;
        }
        manifest["file_signatures"] = signatures;
        save(&state, &manifest)
    })();
    if result.is_err() {
        let mut failed = false;
        for change in changes[..done].iter().rev() {
            let restore = (|| -> Result<()> {
                let target = safe(&app, &change.name)?;
                if let Some(hash) = &change.original {
                    copy_with_options(
                        &safe(&backup, &change.name)?,
                        &target,
                        true,
                        Some(hash),
                        false,
                    )
                    .map(|_| ())
                } else {
                    fs::remove_file(target)
                }
            })();
            failed |= restore.is_err();
        }
        if failed {
            return Err(Error::other(
                "源码同步回滚不完整，请检查 backups/source-updates 中的原始备份",
            ));
        }
    }
    result
}

pub fn command(args: &[String]) -> Result<()> {
    let [payload, home] = args else {
        return Err(Error::other("缺少安装目录参数"));
    };
    let (payload, home) = (Path::new(payload), Path::new(home));
    if !payload.is_absolute() || !home.is_absolute() {
        return Err(Error::other("安装目录必须为绝对路径"));
    }
    metadata(payload)?;
    metadata(home)?;
    let manifest = read(&safe(payload, "manifest.json")?)?;
    if manifest["layout"] != 3
        || manifest["version"] != env!("CARGO_PKG_VERSION")
        || manifest["target"] != "x86_64-pc-windows-msvc"
    {
        return Err(Error::other("安装载荷版本、布局或平台不符"));
    }
    fs::create_dir_all(home)?;
    let (p, h) = (payload.canonicalize()?, home.canonicalize()?);
    if p.starts_with(&h) || h.starts_with(&p) {
        return Err(Error::other("安装目录与工作区重叠"));
    }
    // Pass the canonical extended-length path for filesystem ops (long Windows paths > MAX_PATH)
    // while keeping the caller's spelling (`home`) for matching/rewriting user config paths
    // (which may use either Windows 8.3 short names or expanded long names).
    if let Err(error) = layout::initialize_with_display(&h, home) {
        append_startup_log(
            &h,
            "ERROR",
            "prepare-workspace",
            &format!("工作区布局迁移失败：{error}"),
        );
        return Err(error);
    }
    if let Err(error) = install(&p, &h, manifest) {
        append_startup_log(
            &h,
            "ERROR",
            "prepare-workspace",
            &format!("工作区源码同步失败：{error}"),
        );
        return Err(error);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn synchronizes_legacy_files_with_long_backup_paths() {
        let fixture = tempfile::tempdir().unwrap();
        let home = fixture.path().join("workspace");
        let payload = fixture.path().join("payload");
        let legacy = format!(
            "legacy-uploader/{}/{}/bidiProtocolPermissions.js",
            "a".repeat(65),
            "b".repeat(65)
        );
        let old = home.join("app").join(&legacy);
        fs::create_dir_all(old.parent().unwrap()).unwrap();
        fs::write(&old, b"legacy").unwrap();
        let old_hash = digest(&mut File::open(&old).unwrap()).unwrap();
        fs::create_dir_all(home.join("state")).unwrap();
        save(&home.join("state/layout.json"), &json!({"version": 2})).unwrap();
        save(
            &home.join("state/installed.json"),
            &json!({"build": "old", "files": {(legacy.clone()): old_hash}}),
        )
        .unwrap();
        fs::create_dir_all(payload.join("app")).unwrap();
        save(
            &payload.join("manifest.json"),
            &json!({
                "layout": 3,
                "version": env!("CARGO_PKG_VERSION"),
                "target": "x86_64-pc-windows-msvc",
                "build": "new",
                "files": {},
                "defaults": [],
                "default_hashes": {},
            }),
        )
        .unwrap();

        command(&[
            payload.to_string_lossy().into_owned(),
            home.to_string_lossy().into_owned(),
        ])
        .unwrap();

        let backup = fs::read_dir(home.join("backups/source-updates"))
            .unwrap()
            .next()
            .unwrap()
            .unwrap()
            .path()
            .join(legacy);
        assert!(backup.to_string_lossy().encode_utf16().count() >= 260);
        assert_eq!(fs::read(backup).unwrap(), b"legacy");
        assert!(!old.exists());
        assert_eq!(read(&home.join("state/installed.json")).unwrap()["build"], "new");
    }
}
