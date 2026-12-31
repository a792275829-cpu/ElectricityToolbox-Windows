//! Transactional desktop workspace layout migrations (v1 -> v2 -> v3) with crash recovery.
use super::*;
use serde::{Deserialize, Serialize};
use std::os::windows::ffi::OsStrExt;
use windows_sys::Win32::Globalization::{CompareStringOrdinal, CSTR_EQUAL};

const DIRS: [&str; 7] = [
    "app", "data", "samples", "state", "backups", "logs", "cache",
];

const V2_TO_V3_FILES: [(&str, &str); 4] = [
    (
        "500kV断面分析/500kV节点拓扑.md",
        "modules/analysis/section_analysis/node_topology.md",
    ),
    (
        "500kV断面分析/接线图.png",
        "modules/analysis/section_analysis/wiring_diagram.png",
    ),
    (
        "每日生产经营情况汇报自动生成工具/模板/每日生产经营情况汇报（自动）.docx",
        "modules/reports/daily_report/templates/daily_production_report.docx",
    ),
    (
        "集团每日上传/templates/省内数据模板.xlsx",
        "modules/upload/group_upload/templates/provincial_data_template.xlsx",
    ),
];

const V2_TO_V3_DIRS: [(&str, &str); 18] = [
    ("电力工具脚本/private-data-uploader-tool", "modules/upload/private_batch_upload"),
    ("电力工具脚本/电力交易分析工具", "modules/analysis/trade_analysis"),
    ("电力工具脚本/电量汇总工具", "modules/upload/energy_summary"),
    ("每日生产经营情况汇报自动生成工具", "modules/reports/daily_report"),
    ("功率调整收益统计表更新", "modules/collectors/power_benefit"),
    ("南方分公司电力市场日报", "modules/reports/market_report"),
    ("广东运行日报PDF解析", "modules/reports/daily_pdf_parser"),
    ("交易系统信息更新", "modules/collectors/transaction_info"),
    ("500kV断面分析", "modules/analysis/section_analysis"),
    ("上网电量抓取", "modules/collectors/online_energy"),
    ("风力预测截图", "modules/collectors/wind_forecast"),
    ("现货价格更新", "modules/collectors/spot_price"),
    ("功率调整助手", "modules/analysis/power_adjust"),
    ("广东电价预测", "modules/analysis/guangdong_price"),
    ("集团每日上传", "modules/upload/group_upload"),
    ("市场表更新", "modules/collectors/market_table"),
    ("电力工具箱", "core"),
    ("wps自动", "modules/upload/wps_writer"),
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

fn map_v2_to_v3(rel: &str) -> Option<String> {
    for (old_file, new_file) in V2_TO_V3_FILES {
        if rel == old_file {
            return Some(new_file.to_owned());
        }
    }
    for (old_dir, new_dir) in V2_TO_V3_DIRS {
        if rel == old_dir {
            return Some(new_dir.to_owned());
        }
        if let Some(tail) = rel.strip_prefix(&format!("{old_dir}/")) {
            return Some(format!("{new_dir}/{tail}"));
        }
    }
    None
}

const LEGACY_BROWSER_PROFILES: [&str; 3] = [
    "wps-browser-profile",
    ".browser-profile",
    ".browser-profile-uploader",
];

const LEGACY_BROWSER_FILES: [&str; 2] = ["wps-chrome.pid", "wps-chrome-state.json"];

fn is_legacy_profile_name(name: &str) -> bool {
    LEGACY_BROWSER_PROFILES.contains(&name)
}

fn is_legacy_browser_file(rel: &str) -> bool {
    rel.rsplit('/')
        .next()
        .is_some_and(|name| LEGACY_BROWSER_FILES.contains(&name))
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

fn scan_v3(
    root: &Path,
    dir: &Path,
    items: &mut Vec<String>,
    legacy_profiles: &mut Vec<String>,
    dirs: &mut Vec<PathBuf>,
) -> Result<()> {
    for child in fs::read_dir(dir)? {
        let path = child?.path();
        let meta = fs::symlink_metadata(&path)?;
        let rel = path
            .strip_prefix(root)
            .unwrap()
            .to_str()
            .ok_or_else(|| Error::other("旧目录文件名无效"))?
            .replace('\\', "/");
        if meta.is_dir() && meta.file_attributes() & 0x400 == 0 {
            let folder_name = rel.rsplit('/').next().unwrap_or("");
            if is_legacy_profile_name(folder_name) && map_v2_to_v3(&rel).is_some() {
                legacy_profiles.push(rel);
            } else {
                scan_v3(root, &path, items, legacy_profiles, dirs)?;
                dirs.push(path);
            }
        } else {
            items.push(rel);
        }
    }
    Ok(())
}

fn prune_empty_dirs(dir: &Path) -> Result<bool> {
    let meta = match fs::symlink_metadata(dir) {
        Ok(m) => m,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(true),
        Err(e) => return Err(e),
    };
    if !meta.is_dir() || meta.file_attributes() & 0x400 != 0 {
        return Ok(false);
    }
    let mut all_empty = true;
    for child in fs::read_dir(dir)? {
        let path = child?.path();
        let child_meta = fs::symlink_metadata(&path)?;
        if child_meta.is_dir() && child_meta.file_attributes() & 0x400 == 0 {
            if !prune_empty_dirs(&path)? {
                all_empty = false;
            }
        } else {
            all_empty = false;
        }
    }
    if all_empty {
        fs::remove_dir(dir)?;
    }
    Ok(all_empty)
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

fn move_entry_labeled(home: &Path, from_rel: &str, to_rel: &str) -> Result<()> {
    let from = leaf(home, from_rel)?;
    let to = leaf(home, to_rel)?;
    move_entry(&from, &to).map_err(|error| {
        Error::new(
            error.kind(),
            format!("无法迁移 `{from_rel}` -> `{to_rel}`（可能正被其他程序占用）：{error}"),
        )
    })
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

fn recover_v2(home: &Path, journal: &Path) -> Result<()> {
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

fn recover_v3(home: &Path, journal: &Path) -> Result<()> {
    if !journal.try_exists()? {
        return Ok(());
    }
    let plan: Journal = serde_json::from_slice(&fs::read(journal)?)?;
    for name in &plan.rewritten_configs {
        if !config(name) {
            return Err(Error::other("配置恢复记录无效"));
        }
        let backup = safe(home, &format!("backups/layout-v2-configs/{name}"))?;
        let target = safe(home, name)?;
        if backup.try_exists()? && target.try_exists()? {
            copy(&backup, &target, true, None)?
        }
    }
    for (from, to) in plan.moves.iter().rev() {
        if !from.starts_with("data/") || !to.starts_with("data/") {
            return Err(Error::other("v3 迁移恢复记录无效"));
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
fn relative_to_base<'a>(path: &'a Path, base_dir: &Path) -> Option<&'a Path> {
    let mut parts = path.components();
    for base in base_dir.components() {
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

fn rewrite_v2(
    value: &mut Value,
    bases: &[(PathBuf, PathBuf)],
    managed: &HashSet<String>,
) -> Result<()> {
    match value {
        Value::Object(map) => {
            for v in map.values_mut() {
                rewrite_v2(v, bases, managed)?
            }
        }
        Value::Array(list) => {
            for v in list {
                rewrite_v2(v, bases, managed)?
            }
        }
        Value::String(path) if Path::new(path).is_absolute() => {
            let path_abs = plain_path(&std::path::absolute(&*path)?);
            for (legacy_base, home_base) in bases {
                if let Some(rel) = relative_to_base(&path_abs, legacy_base) {
                    let name = rel.to_string_lossy().replace('\\', "/");
                    if !name.is_empty() {
                        let target = destination(&name, managed);
                        if !valid_name(&target) {
                            return Err(Error::other("非法迁移路径"));
                        }
                        *path = home_base
                            .join(target.replace('/', "\\"))
                            .to_string_lossy()
                            .into_owned();
                        break;
                    }
                }
            }
        }
        _ => (),
    }
    Ok(())
}

fn rewrite_v3(value: &mut Value, homes: &[PathBuf]) -> Result<()> {
    match value {
        Value::Object(map) => {
            for v in map.values_mut() {
                rewrite_v3(v, homes)?
            }
        }
        Value::Array(list) => {
            for v in list {
                rewrite_v3(v, homes)?
            }
        }
        Value::String(path) if Path::new(path).is_absolute() => {
            let path_abs = plain_path(&std::path::absolute(&*path)?);
            'outer: for home_base in homes {
                let data_base = home_base.join("data");
                let app_base = home_base.join("app");
                for (prefix, base) in [("data", &data_base), ("app", &app_base)] {
                    if let Some(rel) = relative_to_base(&path_abs, base) {
                        let name = rel.to_string_lossy().replace('\\', "/");
                        if let Some(mapped) = map_v2_to_v3(&name) {
                            let target = format!("{prefix}/{mapped}");
                            if !valid_name(&target) {
                                return Err(Error::other("非法迁移路径"));
                            }
                            *path = home_base
                                .join(target.replace('/', "\\"))
                                .to_string_lossy()
                                .into_owned();
                            break 'outer;
                        }
                    }
                }
            }
        }
        _ => (),
    }
    Ok(())
}

fn display_homes(home: &Path, display_home: &Path) -> Vec<PathBuf> {
    let mut homes = Vec::with_capacity(2);
    let primary = plain_path(display_home);
    let canonical = plain_path(home);
    homes.push(primary.clone());
    if canonical != primary {
        homes.push(canonical);
    }
    homes
}

fn migrate_v1_to_v2(
    home: &Path,
    display_home: &Path,
    state: &Path,
    journal: &Path,
) -> Result<()> {
    recover_v2(home, journal)?;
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
    save(journal, &serde_json::to_value(&plan)?)?;
    let mut counts: BTreeMap<_, usize> = DIRS.into_iter().map(|name| (name, 0)).collect();
    let rewrite_bases: Vec<(PathBuf, PathBuf)> = display_homes(home, display_home)
        .into_iter()
        .map(|h| (h.join("workspace"), h))
        .collect();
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
            rewrite_v2(&mut next, &rewrite_bases, &managed)?;
            if original == next {
                continue;
            }
            let backup = safe(home, &format!("backups/layout-v1-configs/{name}"))?;
            copy(&path, &backup, true, None)?;
            plan.rewritten_configs.push(name.clone());
            save(journal, &serde_json::to_value(&plan)?)?;
            save(&path, &next)?;
        }
        save(
            state,
            &json!({"version":2,"moved_files":counts,"rewritten_configs":plan.rewritten_configs.len()}),
        )
    })();
    if outcome.is_err() {
        recover_v2(home, journal)?;
        return outcome;
    }
    fs::remove_file(journal)?;
    for dir in dirs {
        let _ = fs::remove_dir(dir);
    }
    let _ = fs::remove_dir(legacy);
    Ok(())
}

fn migrate_v2_to_v3(
    home: &Path,
    display_home: &Path,
    state: &Path,
    journal: &Path,
) -> Result<()> {
    recover_v3(home, journal)?;
    let data_dir = safe(home, "data")?;
    let _app_dir = safe(home, "app")?;
    let homes = display_homes(home, display_home);
    let mut items = Vec::new();
    let mut legacy_profiles = Vec::new();
    let mut dirs = Vec::new();
    if data_dir.try_exists()? {
        scan_v3(&data_dir, &data_dir, &mut items, &mut legacy_profiles, &mut dirs)?;
    }
    let mut plan = Journal::default();
    let mut best_effort_files = Vec::new();
    let mut targets = HashSet::new();
    let mut all_final_files = Vec::new();
    for rel in &items {
        if let Some(mapped) = map_v2_to_v3(rel) {
            let to = format!("data/{mapped}");
            if is_legacy_browser_file(rel) {
                best_effort_files.push((format!("data/{rel}"), to));
                continue;
            }
            if !targets.insert(collision_key(&to).map_err(Error::other)?)
                || exists(&leaf(home, &to)?)?
            {
                return Err(Error::other(format!(
                    "v3 迁移目标冲突（`{to}` 已存在），已保留用户数据"
                )));
            }
            plan.moves.push((format!("data/{rel}"), to.clone()));
            all_final_files.push(to);
        } else {
            all_final_files.push(format!("data/{rel}"));
        }
    }
    save(journal, &serde_json::to_value(&plan)?)?;
    let mut counts: BTreeMap<_, usize> = DIRS.into_iter().map(|name| (name, 0)).collect();
    let mut skipped_legacy = Vec::new();
    let outcome = (|| -> Result<()> {
        for (from, to) in &plan.moves {
            move_entry_labeled(home, from, to)?;
            *counts.get_mut("data").unwrap() += 1;
        }
        for name in &all_final_files {
            if !config(name) {
                continue;
            }
            let path = leaf(home, name)?;
            if fs::symlink_metadata(&path)?.file_attributes() & 0x400 != 0 {
                continue;
            }
            let original = read(&path)?;
            let mut next = original.clone();
            rewrite_v3(&mut next, &homes)?;
            if original == next {
                continue;
            }
            let backup = safe(home, &format!("backups/layout-v2-configs/{name}"))?;
            copy(&path, &backup, true, None)?;
            plan.rewritten_configs.push(name.clone());
            save(journal, &serde_json::to_value(&plan)?)?;
            save(&path, &next)?;
        }
        // Best-effort migration for legacy browser profile directories and PID/state files:
        // these are obsolete Chromium caches (auth now uses cookie JSON files) and may be held
        // open by an external browser process during an update. Never block or roll back the
        // business migration when a legacy browser profile is locked.
        for old_rel in &legacy_profiles {
            let Some(mapped) = map_v2_to_v3(old_rel) else {
                continue;
            };
            let from_rel = format!("data/{old_rel}");
            let to_rel = format!("data/{mapped}");
            let (src, dst) = match (leaf(home, &from_rel), leaf(home, &to_rel)) {
                (Ok(src), Ok(dst)) => (src, dst),
                (Err(e), _) | (_, Err(e)) => {
                    skipped_legacy.push(from_rel.clone());
                    append_startup_log(
                        home,
                        "WARN",
                        "layout-v3",
                        &format!("跳过路径无效的遗留浏览器目录 `{from_rel}`：{e}"),
                    );
                    continue;
                }
            };
            if exists(&dst).unwrap_or(true) {
                let _ = prune_empty_dirs(&dst);
                if exists(&dst).unwrap_or(true) {
                    skipped_legacy.push(from_rel.clone());
                    append_startup_log(
                        home,
                        "WARN",
                        "layout-v3",
                        &format!("目标遗留浏览器目录 `{to_rel}` 已存在且非空，已跳过迁移 `{from_rel}`"),
                    );
                    continue;
                }
            }
            if let Some(parent) = dst.parent() {
                let _ = fs::create_dir_all(parent);
            }
            match fs::rename(&src, &dst) {
                Ok(()) => *counts.get_mut("data").unwrap() += 1,
                Err(error) => {
                    skipped_legacy.push(from_rel.clone());
                    append_startup_log(
                        home,
                        "WARN",
                        "layout-v3",
                        &format!(
                            "跳过被占用或无法迁移的遗留浏览器目录 `{from_rel}` -> `{to_rel}`：{error}"
                        ),
                    );
                }
            }
        }
        for (from_rel, to_rel) in &best_effort_files {
            if let (Ok(src), Ok(dst)) = (leaf(home, from_rel), leaf(home, to_rel)) {
                if !exists(&dst).unwrap_or(true) {
                    if let Some(parent) = dst.parent() {
                        let _ = fs::create_dir_all(parent);
                    }
                    match fs::rename(&src, &dst) {
                        Ok(()) => *counts.get_mut("data").unwrap() += 1,
                        Err(error) => {
                            append_startup_log(
                                home,
                                "WARN",
                                "layout-v3",
                                &format!("跳过被占用的遗留浏览器状态文件 `{from_rel}`：{error}"),
                            );
                        }
                    }
                }
            }
        }
        let mut state_value = json!({
            "version": 3,
            "moved_files": counts,
            "rewritten_configs": plan.rewritten_configs.len()
        });
        if !skipped_legacy.is_empty() {
            state_value["skipped_legacy_profiles"] = json!(skipped_legacy);
        }
        save(state, &state_value)
    })();
    if outcome.is_err() {
        recover_v3(home, journal)?;
        return outcome;
    }
    fs::remove_file(journal)?;
    for dir in dirs {
        if let Ok(rel) = dir.strip_prefix(&data_dir) {
            let rel_str = rel.to_string_lossy().replace('\\', "/");
            if map_v2_to_v3(&rel_str).is_some() || rel_str == "电力工具脚本" {
                let _ = fs::remove_dir(dir);
            }
        }
    }
    Ok(())
}

#[cfg(test)]
pub(super) fn initialize(home: &Path) -> Result<()> {
    initialize_with_display(home, home)
}

pub(super) fn initialize_with_display(home: &Path, display_home: &Path) -> Result<()> {
    let state = safe(home, "state/layout.json")?;
    let journal_v2 = safe(home, "state/layout-pending.json")?;
    let journal_v3 = safe(home, "state/layout-v3-pending.json")?;
    for dir in DIRS {
        fs::create_dir_all(safe(home, dir)?)?;
    }
    if state.try_exists()? {
        match read(&state)?["version"].as_u64() {
            Some(3) => {
                if journal_v2.try_exists()? {
                    fs::remove_file(&journal_v2)?;
                }
                if journal_v3.try_exists()? {
                    fs::remove_file(&journal_v3)?;
                }
                return Ok(());
            }
            Some(2) => {
                if journal_v2.try_exists()? {
                    fs::remove_file(&journal_v2)?;
                }
                return migrate_v2_to_v3(home, display_home, &state, &journal_v3);
            }
            _ => return Err(Error::other("无法识别桌面目录版本")),
        }
    }
    let legacy = safe(home, "workspace")?;
    if !legacy.try_exists()? && !journal_v2.try_exists()? {
        recover_v3(home, &journal_v3)?;
        let counts: BTreeMap<_, usize> = DIRS.into_iter().map(|name| (name, 0)).collect();
        return save(
            &state,
            &json!({"version":3,"moved_files":counts,"rewritten_configs":0}),
        );
    }
    migrate_v1_to_v2(home, display_home, &state, &journal_v2)?;
    migrate_v2_to_v3(home, display_home, &state, &journal_v3)
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn fresh_initialize_creates_v3_layout() {
        let dir = tempdir().unwrap();
        initialize(dir.path()).unwrap();
        let state = read(&dir.path().join("state/layout.json")).unwrap();
        assert_eq!(state["version"], 3);
        // Idempotent re-run
        initialize(dir.path()).unwrap();
    }

    #[test]
    fn migrates_v2_data_and_rewrites_config_paths() {
        let dir = tempdir().unwrap();
        let home = dir.path();
        for d in DIRS {
            fs::create_dir_all(home.join(d)).unwrap();
        }
        save(&home.join("state/layout.json"), &json!({"version": 2})).unwrap();

        let old_online = home.join("data/上网电量抓取");
        fs::create_dir_all(&old_online).unwrap();
        fs::write(old_online.join("auth_state.json"), r#"{"cookies":[]}"#).unwrap();

        let old_core = home.join("data/电力工具箱");
        fs::create_dir_all(&old_core).unwrap();
        let old_topo = home.join(r"app\500kV断面分析\500kV节点拓扑.md");
        let old_out = home.join(r"data\南方分公司电力市场日报\输出");
        save(
            &old_core.join("file_dialog_settings.json"),
            &json!({
                "topology": old_topo.to_string_lossy(),
                "report_out": old_out.to_string_lossy(),
                "external": r"D:\outside\keep.xlsx"
            }),
        )
        .unwrap();

        let old_uploader = home.join("data/电力工具脚本/private-data-uploader-tool");
        fs::create_dir_all(&old_uploader).unwrap();
        fs::write(old_uploader.join("upload.config.json"), r#"{"ok":true}"#).unwrap();

        initialize(home).unwrap();

        assert_eq!(read(&home.join("state/layout.json")).unwrap()["version"], 3);
        assert!(home
            .join("data/modules/collectors/online_energy/auth_state.json")
            .is_file());
        assert!(home
            .join("data/modules/upload/private_batch_upload/upload.config.json")
            .is_file());
        assert!(!home.join("data/上网电量抓取").exists());
        assert!(!home.join("data/电力工具脚本").exists());

        let settings = read(&home.join("data/core/file_dialog_settings.json")).unwrap();
        assert_eq!(
            settings["topology"],
            home.join(r"app\modules\analysis\section_analysis\node_topology.md")
                .to_string_lossy()
                .as_ref()
        );
        assert_eq!(
            settings["report_out"],
            home.join(r"data\modules\reports\market_report\输出")
                .to_string_lossy()
                .as_ref()
        );
        assert_eq!(settings["external"], r"D:\outside\keep.xlsx");
    }

    #[test]
    fn v2_to_v3_conflict_aborts_without_data_loss() {
        let dir = tempdir().unwrap();
        let home = dir.path();
        for d in DIRS {
            fs::create_dir_all(home.join(d)).unwrap();
        }
        save(&home.join("state/layout.json"), &json!({"version": 2})).unwrap();

        fs::create_dir_all(home.join("data/wps自动")).unwrap();
        fs::write(home.join("data/wps自动/wps-auth-state.json"), "old").unwrap();
        fs::create_dir_all(home.join("data/modules/upload/wps_writer")).unwrap();
        fs::write(
            home.join("data/modules/upload/wps_writer/wps-auth-state.json"),
            "new",
        )
        .unwrap();

        assert!(initialize(home).is_err());
        assert_eq!(
            fs::read_to_string(home.join("data/wps自动/wps-auth-state.json")).unwrap(),
            "old"
        );
        assert_eq!(
            fs::read_to_string(home.join("data/modules/upload/wps_writer/wps-auth-state.json"))
                .unwrap(),
            "new"
        );
        assert_eq!(read(&home.join("state/layout.json")).unwrap()["version"], 2);
    }

    #[test]
    fn v2_to_v3_skips_locked_legacy_browser_profile_and_migrates_business_data() {
        use std::os::windows::fs::OpenOptionsExt;

        let dir = tempdir().unwrap();
        let home = dir.path().canonicalize().unwrap();
        for d in DIRS {
            fs::create_dir_all(home.join(d)).unwrap();
        }
        save(&home.join("state/layout.json"), &json!({"version": 2})).unwrap();

        let old_wps = home.join("data/wps自动");
        let old_profile = old_wps.join("wps-browser-profile");
        fs::create_dir_all(&old_profile).unwrap();
        fs::write(old_wps.join("wps-auth-state.json"), r#"{"cookies":[]}"#).unwrap();
        let locked_file = old_profile.join("CrashpadMetrics-active.pma");
        fs::write(&locked_file, b"mapped").unwrap();

        // Hold an exclusive handle just like an active Chromium crashpad/profile process.
        let _lock = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .share_mode(0)
            .open(&locked_file)
            .unwrap();

        initialize(&home).unwrap();

        let state = read(&home.join("state/layout.json")).unwrap();
        assert_eq!(state["version"], 3);
        assert!(home
            .join("data/modules/upload/wps_writer/wps-auth-state.json")
            .is_file());
        assert_eq!(
            state["skipped_legacy_profiles"],
            json!(["data/wps自动/wps-browser-profile"])
        );
        let log = fs::read_to_string(home.join("logs/desktop-startup.log")).unwrap();
        assert!(log.contains("wps-browser-profile"), "{log}");
    }

    #[test]
    fn v2_to_v3_rolls_back_and_reports_path_when_business_file_is_locked() {
        use std::os::windows::fs::OpenOptionsExt;

        let dir = tempdir().unwrap();
        let home = dir.path().canonicalize().unwrap();
        for d in DIRS {
            fs::create_dir_all(home.join(d)).unwrap();
        }
        save(&home.join("state/layout.json"), &json!({"version": 2})).unwrap();

        let old_online = home.join("data/上网电量抓取");
        let old_wps = home.join("data/wps自动");
        fs::create_dir_all(&old_online).unwrap();
        fs::create_dir_all(&old_wps).unwrap();
        fs::write(old_online.join("auth_state.json"), "keep-online").unwrap();
        let locked_business = old_wps.join("wps-auth-state.json");
        fs::write(&locked_business, "keep-wps").unwrap();

        let _lock = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .share_mode(0)
            .open(&locked_business)
            .unwrap();

        let error = initialize(&home).unwrap_err().to_string();
        assert!(error.contains("wps-auth-state.json"), "{error}");
        assert_eq!(read(&home.join("state/layout.json")).unwrap()["version"], 2);
        assert_eq!(
            fs::read_to_string(old_online.join("auth_state.json")).unwrap(),
            "keep-online"
        );
    }

    #[test]
    fn v2_to_v3_handles_long_paths_and_rewrites_clean_config_paths() {
        let dir = tempdir().unwrap();
        let plain_home = plain_path(&dir.path().canonicalize().unwrap());
        let canonical_home = dir.path().canonicalize().unwrap();
        for d in DIRS {
            fs::create_dir_all(canonical_home.join(d)).unwrap();
        }
        save(&canonical_home.join("state/layout.json"), &json!({"version": 2})).unwrap();

        let deep_rel = format!(
            "南方分公司电力市场日报/{}/{}/report.xlsx",
            "a".repeat(95),
            "b".repeat(95)
        );
        let deep_src = canonical_home.join("data").join(deep_rel.replace('/', "\\"));
        fs::create_dir_all(deep_src.parent().unwrap()).unwrap();
        fs::write(&deep_src, b"xlsx-bytes").unwrap();

        let old_core = canonical_home.join("data/电力工具箱");
        fs::create_dir_all(&old_core).unwrap();
        save(
            &old_core.join("file_dialog_settings.json"),
            &json!({
                "report_out": plain_home.join(r"data\南方分公司电力市场日报\输出").to_string_lossy(),
            }),
        )
        .unwrap();

        initialize(&canonical_home).unwrap();

        let deep_dst = canonical_home.join(
            format!(
                r"data\modules\reports\market_report\{}\{}\report.xlsx",
                "a".repeat(95),
                "b".repeat(95)
            ),
        );
        assert!(deep_dst.to_string_lossy().encode_utf16().count() >= 260);
        assert_eq!(fs::read(&deep_dst).unwrap(), b"xlsx-bytes");

        let settings = read(&canonical_home.join("data/core/file_dialog_settings.json")).unwrap();
        let rewritten = settings["report_out"].as_str().unwrap();
        assert!(!rewritten.starts_with(r"\\?\"), "{rewritten}");
        assert_eq!(
            rewritten,
            plain_home
                .join(r"data\modules\reports\market_report\输出")
                .to_string_lossy()
                .as_ref()
        );
    }

    #[test]
    fn v2_to_v3_prunes_leftover_empty_legacy_profile_dirs_and_moves_profile() {
        let dir = tempdir().unwrap();
        let home = dir.path().canonicalize().unwrap();
        for d in DIRS {
            fs::create_dir_all(home.join(d)).unwrap();
        }
        save(&home.join("state/layout.json"), &json!({"version": 2})).unwrap();

        let old_profile = home.join("data/wps自动/wps-browser-profile");
        fs::create_dir_all(&old_profile).unwrap();
        fs::write(old_profile.join("Local State"), "{}").unwrap();
        // Simulate empty leftover directories from a previous interrupted attempt.
        fs::create_dir_all(
            home.join("data/modules/upload/wps_writer/wps-browser-profile/Crashpad/reports"),
        )
        .unwrap();

        initialize(&home).unwrap();

        assert!(home
            .join("data/modules/upload/wps_writer/wps-browser-profile/Local State")
            .is_file());
        assert!(!old_profile.exists());
    }
}
