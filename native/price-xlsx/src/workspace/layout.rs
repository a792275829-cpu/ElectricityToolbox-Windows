//! Reuse layout v2 and its pending journal, including interrupted Python migrations.
use super::*;
use serde::{Deserialize, Serialize};
use std::os::windows::ffi::OsStrExt;
use windows_sys::Win32::Globalization::{CompareStringOrdinal, CSTR_EQUAL};

const DIRS: [&str; 7] = [
    "app", "data", "samples", "state", "backups", "logs", "cache",
];
#[derive(Serialize, Deserialize, Default)]
struct Journal {
    moves: Vec<(String, String)>,
    #[serde(default)]
    rewritten_configs: Vec<String>,
}
fn destination(name: &str, managed: &HashSet<String>) -> String {
    if name == "测试样例" {
        return "samples".into();
    }
    if name == ".toolbox/desktop/installed.json" {
        return "state/installed.json".into();
    }
    for (from, to) in [
        ("测试样例/", "samples/"),
        (".toolbox/desktop/backups/", "backups/source-updates/"),
        (".toolbox/migrations/", "backups/migrations/"),
    ] {
        if let Some(tail) = name.strip_prefix(from) {
            return format!("{to}{tail}");
        }
    }
    let dir = if name.split('/').any(|s| s == "__pycache__") {
        "cache/legacy"
    } else if managed.contains(&name.to_uppercase()) {
        "app"
    } else {
        "data"
    };
    format!("{dir}/{name}")
}
fn scan(root: &Path, dir: &Path, items: &mut Vec<String>, dirs: &mut Vec<PathBuf>) -> Result<()> {
    for child in fs::read_dir(dir)? {
        let path = child?.path();
        let meta = fs::symlink_metadata(&path)?;
        if meta.is_dir() && meta.file_attributes() & 0x400 == 0 {
            scan(root, &path, items, dirs)?;
            dirs.push(path);
        } else {
            items.push(
                path.strip_prefix(root)
                    .unwrap()
                    .to_str()
                    .ok_or_else(|| Error::other("旧目录文件名无效"))?
                    .replace('\\', "/"),
            );
        }
    }
    Ok(())
}
// Profile symlinks are moved as leaf entries. Never follow them or a parent junction.
fn leaf(home: &Path, name: &str) -> Result<PathBuf> {
    if !valid_name(name) {
        return Err(Error::other("非法迁移路径"));
    }
    if let Some((parent, _)) = name.rsplit_once('/') {
        safe(home, parent)?;
    }
    Ok(home.join(name.replace('/', "\\")))
}
fn exists(path: &Path) -> Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e),
    }
}
fn move_entry(from: &Path, to: &Path) -> Result<()> {
    fs::create_dir_all(to.parent().unwrap())?;
    if exists(to)? {
        return Err(Error::other("迁移目标已存在，两份文件均已保留"));
    }
    fs::rename(from, to)
}
fn config(name: &str) -> bool {
    name.starts_with("data/")
        && matches!(
            name.rsplit('/').next(),
            Some(
                "config.json"
                    | "upload.config.json"
                    | "wps_excel_to_kdocs_config.json"
                    | "file_dialog_settings.json"
            )
        )
        && !name.split('/').any(|p| {
            matches!(
                p,
                ".browser-profile" | ".browser-profile-uploader" | "wps-browser-profile"
            )
        })
}
fn recover(home: &Path, journal: &Path) -> Result<()> {
    if !journal.try_exists()? {
        return Ok(());
    }
    let plan: Journal = serde_json::from_slice(&fs::read(journal)?)?;
    for name in &plan.rewritten_configs {
        if !config(name) || !plan.moves.iter().any(|(_, dst)| dst == name) {
            return Err(Error::other("配置恢复记录无效"));
        }
        let backup = safe(home, &format!("backups/layout-v1-configs/{name}"))?;
        let target = safe(home, name)?;
        if target.try_exists()? {
            copy(&backup, &target, true, None)?
        }
    }
    for (from, to) in plan.moves.iter().rev() {
        if !from.starts_with("workspace/")
            || !matches!(
                to.split('/').next(),
                Some("app" | "data" | "samples" | "backups" | "cache")
            ) && to != "state/installed.json"
        {
            return Err(Error::other("迁移恢复记录无效"));
        }
        let (a, b) = (leaf(home, from)?, leaf(home, to)?);
        match (exists(&a)?, exists(&b)?) {
            (false, true) => move_entry(&b, &a)?,
            (true, false) => (),
            _ => return Err(Error::other("目录迁移恢复遇到冲突或文件缺失，已停止")),
        }
    }
    fs::remove_file(journal)
}
// Config paths can refer to files already moved, so canonicalizing the entire
// path would fail. Compare complete Windows path components, never text prefixes.
fn relative_to_legacy<'a>(path: &'a Path, legacy: &Path) -> Option<&'a Path> {
    let mut parts = path.components();
    for base in legacy.components() {
        let current = parts.next()?;
        if current == base {
            continue;
        }
        let a: Vec<_> = current.as_os_str().encode_wide().collect();
        let b: Vec<_> = base.as_os_str().encode_wide().collect();
        // SAFETY: both nonempty components are live UTF-16 buffers with explicit lengths.
        if unsafe {
            CompareStringOrdinal(a.as_ptr(), a.len() as i32, b.as_ptr(), b.len() as i32, 1)
        } != CSTR_EQUAL
        {
            return None;
        }
    }
    Some(parts.as_path())
}
fn rewrite(value: &mut Value, home: &Path, legacy: &Path, managed: &HashSet<String>) -> Result<()> {
    match value {
        Value::Object(map) => {
            for v in map.values_mut() {
                rewrite(v, home, legacy, managed)?
            }
        }
        Value::Array(list) => {
            for v in list {
                rewrite(v, home, legacy, managed)?
            }
        }
        Value::String(path) if Path::new(path).is_absolute() => {
            let path_abs = std::path::absolute(&*path)?;
            if let Some(rel) = relative_to_legacy(&path_abs, legacy) {
                let name = rel.to_string_lossy().replace('\\', "/");
                if !name.is_empty() {
                    *path = leaf(home, &destination(&name, managed))?
                        .to_string_lossy()
                        .into_owned()
                }
            }
        }
        _ => (),
    }
    Ok(())
}
pub(super) fn initialize(home: &Path) -> Result<()> {
    let state = safe(home, "state/layout.json")?;
    let journal = safe(home, "state/layout-pending.json")?;
    for dir in DIRS {
        fs::create_dir_all(safe(home, dir)?)?;
    }
    if state.try_exists()? {
        if read(&state)?["version"] != 2 {
            return Err(Error::other("无法识别桌面目录版本"));
        }
        if journal.try_exists()? {
            fs::remove_file(journal)?
        }
        return Ok(());
    }
    recover(home, &journal)?;
    let legacy = safe(home, "workspace")?;
    let mut items = Vec::new();
    let mut dirs = Vec::new();
    let mut plan = Journal::default();
    let mut targets = HashSet::new();
    let previous = if legacy.try_exists()? {
        let path = safe(&legacy, ".toolbox/desktop/installed.json")?;
        if !path.is_file() {
            return Err(Error::other("旧版工作目录缺少发行清单，已停止迁移"));
        }
        scan(&legacy, &legacy, &mut items, &mut dirs)?;
        read(&path)?
    } else {
        json!({"files":{}})
    };
    let managed: HashSet<_> = previous["files"]
        .as_object()
        .ok_or_else(|| Error::other("旧版发行清单无效"))?
        .keys()
        .map(|s| s.to_uppercase())
        .collect();
    for name in items {
        let to = destination(&name, &managed);
        if !targets.insert(collision_key(&to).map_err(Error::other)?) || exists(&leaf(home, &to)?)?
        {
            return Err(Error::other("迁移目标冲突，已保留用户数据"));
        }
        plan.moves.push((format!("workspace/{name}"), to));
    }
    save(&journal, &serde_json::to_value(&plan)?)?;
    let mut counts: BTreeMap<_, usize> = DIRS.into_iter().map(|name| (name, 0)).collect();
    let outcome = (|| -> Result<()> {
        for (from, to) in &plan.moves {
            move_entry(&leaf(home, from)?, &leaf(home, to)?)?;
            *counts.get_mut(to.split('/').next().unwrap()).unwrap() += 1;
        }
        for (_, name) in &plan.moves {
            if !config(name) {
                continue;
            }
            let path = leaf(home, name)?;
            if fs::symlink_metadata(&path)?.file_attributes() & 0x400 != 0 {
                continue;
            }
            let original = read(&path)?;
            let mut next = original.clone();
            rewrite(&mut next, home, &legacy, &managed)?;
            if original == next {
                continue;
            }
            let backup = safe(home, &format!("backups/layout-v1-configs/{name}"))?;
            copy(&path, &backup, true, None)?;
            plan.rewritten_configs.push(name.clone());
            save(&journal, &serde_json::to_value(&plan)?)?;
            save(&path, &next)?;
        }
        save(
            &state,
            &json!({"version":2,"moved_files":counts,"rewritten_configs":plan.rewritten_configs.len()}),
        )
    })();
    if outcome.is_err() {
        recover(home, &journal)?;
        return outcome;
    }
    fs::remove_file(journal)?;
    for dir in dirs {
        let _ = fs::remove_dir(dir);
    }
    let _ = fs::remove_dir(legacy);
    Ok(())
}
