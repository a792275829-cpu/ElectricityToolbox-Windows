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

fn rewrite_v2(value: &mut Value, home: &Path, legacy: &Path, managed: &HashSet<String>) -> Result<()> {
    match value {
        Value::Object(map) => {
            for v in map.values_mut() {
                rewrite_v2(v, home, legacy, managed)?
            }
        }
        Value::Array(list) => {
            for v in list {
                rewrite_v2(v, home, legacy, managed)?
            }
        }
        Value::String(path) if Path::new(path).is_absolute() => {
            let path_abs = std::path::absolute(&*path)?;
            if let Some(rel) = relative_to_base(&path_abs, legacy) {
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

fn rewrite_v3(value: &mut Value, home: &Path, data_dir: &Path, app_dir: &Path) -> Result<()> {
    match value {
        Value::Object(map) => {
            for v in map.values_mut() {
                rewrite_v3(v, home, data_dir, app_dir)?
            }
        }
        Value::Array(list) => {
            for v in list {
                rewrite_v3(v, home, data_dir, app_dir)?
            }
        }
        Value::String(path) if Path::new(path).is_absolute() => {
            let path_abs = std::path::absolute(&*path)?;
            for (prefix, base) in [("data", data_dir), ("app", app_dir)] {
                if let Some(rel) = relative_to_base(&path_abs, base) {
                    let name = rel.to_string_lossy().replace('\\', "/");
                    if let Some(mapped) = map_v2_to_v3(&name) {
                        *path = leaf(home, &format!("{prefix}/{mapped}"))?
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

fn migrate_v1_to_v2(home: &Path, state: &Path, journal: &Path) -> Result<()> {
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
            rewrite_v2(&mut next, home, &legacy, &managed)?;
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

fn migrate_v2_to_v3(home: &Path, state: &Path, journal: &Path) -> Result<()> {
    recover_v3(home, journal)?;
    let data_dir = safe(home, "data")?;
    let app_dir = safe(home, "app")?;
    let mut items = Vec::new();
    let mut dirs = Vec::new();
    if data_dir.try_exists()? {
        scan(&data_dir, &data_dir, &mut items, &mut dirs)?;
    }
    let mut plan = Journal::default();
    let mut targets = HashSet::new();
    let mut all_final_files = Vec::new();
    for rel in &items {
        if let Some(mapped) = map_v2_to_v3(rel) {
            let to = format!("data/{mapped}");
            if !targets.insert(collision_key(&to).map_err(Error::other)?)
                || exists(&leaf(home, &to)?)?
            {
                return Err(Error::other("v3 迁移目标冲突，已保留用户数据"));
            }
            plan.moves.push((format!("data/{rel}"), to.clone()));
            all_final_files.push(to);
        } else {
            all_final_files.push(format!("data/{rel}"));
        }
    }
    save(journal, &serde_json::to_value(&plan)?)?;
    let mut counts: BTreeMap<_, usize> = DIRS.into_iter().map(|name| (name, 0)).collect();
    let outcome = (|| -> Result<()> {
        for (from, to) in &plan.moves {
            move_entry(&leaf(home, from)?, &leaf(home, to)?)?;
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
            rewrite_v3(&mut next, home, &data_dir, &app_dir)?;
            if original == next {
                continue;
            }
            let backup = safe(home, &format!("backups/layout-v2-configs/{name}"))?;
            copy(&path, &backup, true, None)?;
            plan.rewritten_configs.push(name.clone());
            save(journal, &serde_json::to_value(&plan)?)?;
            save(&path, &next)?;
        }
        save(
            state,
            &json!({"version":3,"moved_files":counts,"rewritten_configs":plan.rewritten_configs.len()}),
        )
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

pub(super) fn initialize(home: &Path) -> Result<()> {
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
                return migrate_v2_to_v3(home, &state, &journal_v3);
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
    migrate_v1_to_v2(home, &state, &journal_v2)?;
    migrate_v2_to_v3(home, &state, &journal_v3)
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
}
