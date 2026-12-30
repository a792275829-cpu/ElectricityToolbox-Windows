//! Native task retention maintenance and aggregate-only support diagnostics.
//! Mirrors `电力工具箱/toolbox/tasks/maintenance.py` without spawning Python.
use chrono::{DateTime, Duration, Local, NaiveDate, NaiveDateTime};
use regex::Regex;
use rusqlite::{params, Connection, OpenFlags, OptionalExtension, TransactionBehavior};
use serde_json::{json, Map, Value};
use std::{
    collections::{BTreeMap, HashMap},
    fs,
    io::Write,
    path::Path,
    sync::OnceLock,
    time::UNIX_EPOCH,
};
use uuid::Uuid;

const DEFAULTS: [(&str, i64); 4] = [
    ("history_days", 180),
    ("success_log_days", 7),
    ("failure_log_days", 30),
    ("upload_days", 365),
];

const ERROR_CATEGORIES: [&str; 10] = [
    "input",
    "dependency",
    "authentication",
    "network",
    "permission",
    "external_process",
    "cancelled",
    "interrupted",
    "verification_pending",
    "unknown",
];

#[derive(Clone, Copy)]
struct Policy {
    history_days: i64,
    success_log_days: i64,
    failure_log_days: i64,
    upload_days: i64,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            history_days: 180,
            success_log_days: 7,
            failure_log_days: 30,
            upload_days: 365,
        }
    }
}

impl Policy {
    fn to_json(self) -> Value {
        json!({
            "history_days": self.history_days,
            "success_log_days": self.success_log_days,
            "failure_log_days": self.failure_log_days,
            "upload_days": self.upload_days,
        })
    }
}

fn parse_policy(value: &Value) -> Result<Policy, String> {
    let Some(map) = value.as_object() else {
        return Err("保留天数须为 1 至 36500 的整数。".into());
    };
    if map.len() != DEFAULTS.len() || !DEFAULTS.iter().all(|(k, _)| map.contains_key(*k)) {
        return Err("保留天数须为 1 至 36500 的整数。".into());
    }
    let get = |key: &str| -> Result<i64, String> {
        let Some(v) = map.get(key) else {
            return Err("保留天数须为 1 至 36500 的整数。".into());
        };
        let Some(days) = v.as_i64() else {
            return Err("保留天数须为 1 至 36500 的整数。".into());
        };
        if !(1..=36500).contains(&days) {
            return Err("保留天数须为 1 至 36500 的整数。".into());
        }
        Ok(days)
    };
    let history_days = get("history_days")?;
    let success_log_days = get("success_log_days")?;
    let failure_log_days = get("failure_log_days")?;
    let upload_days = get("upload_days")?;
    if history_days < success_log_days.max(failure_log_days) {
        return Err("任务记录保留天数须覆盖成功和失败日志的保留天数。".into());
    }
    Ok(Policy {
        history_days,
        success_log_days,
        failure_log_days,
        upload_days,
    })
}

fn is_reparse_point(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        (meta.file_attributes() & 0x400) != 0
    }
    #[cfg(not(windows))]
    {
        meta.file_type().is_symlink()
    }
}

fn plain(path: &Path, expect_dir: bool) -> Result<fs::Metadata, String> {
    let info = fs::symlink_metadata(path).map_err(|e| e.to_string())?;
    let ok_kind = if expect_dir {
        info.is_dir()
    } else {
        info.is_file()
    };
    if !ok_kind || is_reparse_point(&info) {
        return Err("维护目录或文件类型异常。".into());
    }
    Ok(info)
}

fn link_count(path: &Path) -> Result<u32, String> {
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::Storage::FileSystem::{
            GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION,
        };
        let file = fs::File::open(path).map_err(|e| e.to_string())?;
        let mut info: BY_HANDLE_FILE_INFORMATION = unsafe { std::mem::zeroed() };
        let ok = unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) };
        if ok == 0 {
            return Err("无法读取文件链接数。".into());
        }
        Ok(info.nNumberOfLinks)
    }
    #[cfg(not(windows))]
    {
        let _ = path;
        Ok(1)
    }
}

fn write_atomic_json(path: &Path, value: &Value) -> Result<(), String> {
    let parent = path.parent().ok_or("无效维护目录")?;
    let mut tmp = tempfile::Builder::new()
        .prefix(".maintenance-")
        .suffix(".tmp")
        .tempfile_in(parent)
        .map_err(|e| e.to_string())?;
    serde_json::to_writer_pretty(&mut tmp, value).map_err(|e| e.to_string())?;
    tmp.write_all(b"\n").map_err(|e| e.to_string())?;
    tmp.flush().map_err(|e| e.to_string())?;
    tmp.as_file().sync_all().map_err(|e| e.to_string())?;
    tmp.persist(path).map_err(|e| e.to_string())?;
    Ok(())
}

fn parse_stamp(raw: Option<&str>) -> Option<NaiveDateTime> {
    let raw = raw?.trim();
    if raw.is_empty() {
        return None;
    }
    if let Ok(dt) = DateTime::parse_from_rfc3339(raw) {
        return Some(dt.with_timezone(&Local).naive_local());
    }
    for fmt in [
        "%Y-%m-%dT%H:%M:%S%.f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S%.f",
        "%Y-%m-%d %H:%M:%S",
    ] {
        if let Ok(dt) = NaiveDateTime::parse_from_str(raw, fmt) {
            return Some(dt);
        }
    }
    NaiveDate::parse_from_str(raw, "%Y-%m-%d")
        .ok()
        .and_then(|d| d.and_hms_opt(0, 0, 0))
}

fn local_naive_to_unix_secs(dt: NaiveDateTime) -> Option<f64> {
    let local = dt.and_local_timezone(Local).earliest()?;
    let secs = local.timestamp() as f64;
    let nanos = f64::from(local.timestamp_subsec_nanos()) * 1e-9;
    Some(secs + nanos)
}

fn log_key(raw: &str) -> Option<String> {
    if raw.is_empty() {
        return None;
    }
    let path = Path::new(raw);
    if !path.is_absolute() {
        return None;
    }
    let resolved = crate::service_config::absolute(path);
    let plain = resolved.to_string_lossy();
    #[cfg(windows)]
    {
        Some(plain.replace('/', "\\").to_lowercase())
    }
    #[cfg(not(windows))]
    {
        Some(plain.into_owned())
    }
}

fn run_log_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^[0-9]{8}_[0-9]{6}_[a-f0-9]{8}\.log$").unwrap())
}

fn remove_log(root: &Path, raw: &str, cutoff: NaiveDateTime) -> Result<bool, String> {
    let target = Path::new(raw);
    let Some(name) = target.file_name().and_then(|s| s.to_str()) else {
        return Ok(false);
    };
    if !run_log_regex().is_match(name) {
        return Ok(false);
    }
    let runs = root.join("logs").join("runs");
    let Some(parent) = target.parent() else {
        return Ok(false);
    };
    let parent_resolved = match fs::canonicalize(parent) {
        Ok(p) => p,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(e.to_string()),
    };
    let runs_resolved = match fs::canonicalize(&runs) {
        Ok(p) => p,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(e.to_string()),
    };
    if parent_resolved != runs_resolved {
        return Ok(false);
    }
    if let Some(logs_dir) = runs.parent() {
        plain(logs_dir, true)?;
    }
    plain(&runs, true)?;
    let target_path = runs.join(name);
    let info = match fs::symlink_metadata(&target_path) {
        Ok(meta) => {
            if !meta.is_file() || is_reparse_point(&meta) {
                return Err("维护目录或文件类型异常。".into());
            }
            meta
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(e.to_string()),
    };
    let nlink = link_count(&target_path)?;
    let mtime = info
        .modified()
        .map_err(|e| e.to_string())?
        .duration_since(UNIX_EPOCH)
        .map_err(|e| e.to_string())?
        .as_secs_f64();
    let cutoff_secs = local_naive_to_unix_secs(cutoff).ok_or("无效截止时间")?;
    if nlink != 1 || mtime >= cutoff_secs {
        return Err("日志仍需保留。".into());
    }
    match fs::remove_file(&target_path) {
        Ok(()) => Ok(true),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e.to_string()),
    }
}

struct TaskRow {
    task_id: String,
    state: String,
    pending: i64,
    owner: Option<i64>,
    finished: Option<NaiveDateTime>,
    meta: Option<Map<String, Value>>,
}

fn load_rows(db: &Connection) -> Result<Vec<TaskRow>, rusqlite::Error> {
    let mut stmt = db.prepare(
        "SELECT task_id,state,pending_verification,owner_pid,finished_at,metadata FROM tasks",
    )?;
    let iter = stmt.query_map([], |row| {
        let task_id: String = row.get(0)?;
        let state: String = row.get(1)?;
        let pending: i64 = row.get(2)?;
        let owner: Option<i64> = row.get(3)?;
        let finished_raw: Option<String> = row.get(4)?;
        let raw_meta: Option<String> = row.get(5)?;
        let meta = raw_meta
            .as_deref()
            .and_then(|s| serde_json::from_str::<Value>(s).ok())
            .and_then(|v| match v {
                Value::Object(map) => Some(map),
                _ => None,
            });
        Ok(TaskRow {
            task_id,
            state,
            pending,
            owner,
            finished: parse_stamp(finished_raw.as_deref()),
            meta,
        })
    })?;
    iter.collect()
}

fn is_terminal(state: &str) -> bool {
    matches!(state, "succeeded" | "failed" | "cancelled")
}

fn is_active_state(state: &str) -> bool {
    matches!(state, "created" | "running" | "cancelling")
}

fn summary(rows: &[TaskRow], now: NaiveDateTime) -> (Value, Value) {
    let cutoff = now - Duration::days(30);
    let (mut active, mut pending, mut succeeded, mut failed, mut cancelled) = (0i64, 0, 0, 0, 0);
    let mut errors: BTreeMap<&str, i64> = BTreeMap::new();
    for row in rows {
        if row.pending == 1 {
            pending += 1;
            continue;
        }
        if is_active_state(&row.state) && row.finished.is_none() {
            active += 1;
        }
        let Some(finished) = row.finished else {
            continue;
        };
        if !is_terminal(&row.state) || finished < cutoff {
            continue;
        }
        match row.state.as_str() {
            "succeeded" => succeeded += 1,
            "failed" => {
                failed += 1;
                let code = row
                    .meta
                    .as_ref()
                    .and_then(|m| m.get("error_detail"))
                    .and_then(Value::as_object)
                    .and_then(|d| d.get("code"))
                    .and_then(Value::as_str)
                    .and_then(|c| ERROR_CATEGORIES.iter().copied().find(|&known| known == c))
                    .unwrap_or("unknown");
                *errors.entry(code).or_insert(0) += 1;
            }
            "cancelled" => cancelled += 1,
            _ => {}
        }
    }
    let counts = json!({
        "active": active,
        "pending": pending,
        "succeeded": succeeded,
        "failed": failed,
        "cancelled": cancelled,
    });
    let mut err_map = Map::new();
    for (k, v) in errors {
        err_map.insert(k.to_string(), json!(v));
    }
    (counts, Value::Object(err_map))
}

fn cleanup(
    tx: &Connection,
    root: &Path,
    rows: &[TaskRow],
    settings: Policy,
    now: NaiveDateTime,
) -> Result<(Value, Vec<String>), rusqlite::Error> {
    let mut logs = 0i64;
    let mut skipped = 0i64;
    let mut removed = Vec::new();
    let valid = rows.iter().all(|r| r.meta.is_some());
    let mut references: HashMap<Option<String>, usize> = HashMap::new();
    for row in rows {
        if let Some(meta) = &row.meta {
            let key = meta
                .get("log_path")
                .and_then(Value::as_str)
                .and_then(log_key);
            *references.entry(key).or_insert(0) += 1;
        }
    }
    let history_cutoff = now - Duration::days(settings.history_days);
    for row in rows {
        if row.pending != 0 || row.owner.is_some() || !is_terminal(&row.state) {
            continue;
        }
        let Some(finished) = row.finished else {
            continue;
        };
        let log_days = if row.state == "succeeded" {
            settings.success_log_days
        } else {
            settings.failure_log_days
        };
        let log_cutoff = now - Duration::days(log_days);
        if finished >= log_cutoff {
            continue;
        }
        let Some(meta) = &row.meta else {
            skipped += 1;
            continue;
        };
        if let Some(raw_val) = meta.get("log_path") {
            let truthy = match raw_val {
                Value::Null => false,
                Value::String(s) => !s.is_empty(),
                Value::Bool(b) => *b,
                Value::Number(n) => n.as_f64().is_some_and(|v| v != 0.0),
                Value::Array(a) => !a.is_empty(),
                Value::Object(o) => !o.is_empty(),
            };
            if truthy {
                let raw = raw_val.as_str().unwrap_or("");
                let key = log_key(raw);
                let count = key
                    .as_ref()
                    .and_then(|k| references.get(&Some(k.clone())))
                    .copied()
                    .unwrap_or(0);
                if !valid || key.is_none() || count != 1 {
                    skipped += 1;
                    continue;
                }
                match remove_log(root, raw, log_cutoff) {
                    Ok(true) => logs += 1,
                    Ok(false) => {}
                    Err(_) => {
                        skipped += 1;
                        continue;
                    }
                }
            }
        }
        if finished < history_cutoff {
            tx.execute("DELETE FROM tasks WHERE task_id=?", [&row.task_id])?;
            removed.push(row.task_id.clone());
        }
    }
    let result = json!({
        "at": now.format("%Y-%m-%dT%H:%M:%S").to_string(),
        "history": removed.len() as i64,
        "logs": logs,
        "skipped": skipped,
    });
    Ok((result, removed))
}

pub fn maintain(root: &Path, params: &Value) -> Result<(Value, Vec<String>), String> {
    let action = params
        .get("action")
        .and_then(Value::as_str)
        .unwrap_or("status");
    if !matches!(action, "status" | "auto" | "save" | "clean" | "export") {
        return Err("未知的任务维护操作。".into());
    }
    let changed = if action == "save" {
        Some(parse_policy(params.get("policy").unwrap_or(&Value::Null))?)
    } else {
        None
    };
    let now = Local::now().naive_local();

    let storage_err = || "无法维护任务记录，请检查磁盘空间、目录权限或稍后重试。".to_owned();
    let root = fs::canonicalize(root).map_err(|_| storage_err())?;
    let directory = root.join(".toolbox");
    let database = directory.join("task_history.sqlite3");
    let settings_path = directory.join("task-retention.json");
    plain(&directory, true).map_err(|e| {
        if e.contains("异常") {
            e
        } else {
            storage_err()
        }
    })?;
    plain(&database, false).map_err(|e| {
        if e.contains("异常") {
            e
        } else {
            storage_err()
        }
    })?;

    let mut db = Connection::open_with_flags(&database, OpenFlags::SQLITE_OPEN_READ_WRITE)
        .map_err(|_| storage_err())?;
    db.busy_timeout(std::time::Duration::from_secs(2))
        .map_err(|_| storage_err())?;
    let tx = db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(|_| storage_err())?;
    let user_version: u32 = tx
        .query_row("PRAGMA user_version", [], |r| r.get(0))
        .map_err(|_| storage_err())?;
    if user_version != 1 {
        return Err("任务历史版本不受支持。".into());
    }

    let mut invalid = false;
    let settings = if let Some(p) = changed {
        p
    } else {
        match fs::symlink_metadata(&settings_path) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Policy::default(),
            Err(_) => return Err(storage_err()),
            Ok(meta) => {
                if !meta.is_file() || is_reparse_point(&meta) {
                    return Err("维护目录或文件类型异常。".into());
                }
                let raw = fs::read_to_string(&settings_path).map_err(|_| storage_err())?;
                match serde_json::from_str::<Value>(&raw)
                    .ok()
                    .and_then(|v| parse_policy(&v).ok())
                {
                    Some(p) => p,
                    None => {
                        invalid = true;
                        Policy::default()
                    }
                }
            }
        }
    };
    if let Some(p) = changed {
        write_atomic_json(&settings_path, &p.to_json()).map_err(|_| storage_err())?;
    }

    tx.execute_batch(
        "CREATE TABLE IF NOT EXISTS task_cleanup (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            at TEXT NOT NULL, history INTEGER NOT NULL, logs INTEGER NOT NULL, skipped INTEGER NOT NULL
        );",
    )
    .map_err(|_| storage_err())?;

    let existing = tx
        .query_row(
            "SELECT at,history,logs,skipped FROM task_cleanup WHERE singleton=1",
            [],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, i64>(2)?,
                    row.get::<_, i64>(3)?,
                ))
            },
        )
        .optional()
        .map_err(|_| storage_err())?;

    let mut last: Option<Value> = None;
    let mut stamp: Option<NaiveDateTime> = None;
    if let Some((at, history, logs, skipped)) = existing {
        if history >= 0 && logs >= 0 && skipped >= 0 {
            if let Some(parsed) = parse_stamp(Some(&at)) {
                stamp = Some(parsed);
                last = Some(json!({
                    "at": parsed.format("%Y-%m-%dT%H:%M:%S").to_string(),
                    "history": history,
                    "logs": logs,
                    "skipped": skipped,
                }));
            }
        }
    }

    let mut rows = load_rows(&tx).map_err(|_| storage_err())?;
    let mut removed = Vec::new();
    let mut cleaned = false;
    let due = action == "clean"
        || (action == "auto" && stamp.is_none_or(|s| s.date() != now.date()));
    let deferred = due
        && rows
            .iter()
            .any(|r| r.owner.is_some() && r.finished.is_none());
    if due && !deferred && !invalid {
        let (cleanup_result, deleted) =
            cleanup(&tx, &root, &rows, settings, now).map_err(|_| storage_err())?;
        cleaned = true;
        removed = deleted;
        tx.execute(
            "INSERT OR REPLACE INTO task_cleanup VALUES (1,?1,?2,?3,?4)",
            params![
                cleanup_result["at"].as_str().unwrap_or(""),
                cleanup_result["history"].as_i64().unwrap_or(0),
                cleanup_result["logs"].as_i64().unwrap_or(0),
                cleanup_result["skipped"].as_i64().unwrap_or(0),
            ],
        )
        .map_err(|_| storage_err())?;
        last = Some(cleanup_result);
        rows = load_rows(&tx).map_err(|_| storage_err())?;
    }

    let (counts, failure_categories) = summary(&rows, now);
    let mut result = json!({
        "policy": settings.to_json(),
        "invalid_policy": invalid,
        "last_cleanup": last,
        "counts": counts,
        "failure_categories": failure_categories,
    });

    if action == "export" {
        let report_dir = directory.join("diagnostics");
        fs::create_dir_all(&report_dir).map_err(|_| storage_err())?;
        plain(&report_dir, true).map_err(|e| {
            if e.contains("异常") {
                e
            } else {
                storage_err()
            }
        })?;
        let uuid_hex = Uuid::new_v4().simple().to_string();
        let file = report_dir.join(format!(
            "task-diagnostics-{}-{}.json",
            now.format("%Y%m%d-%H%M%S"),
            &uuid_hex[..8]
        ));
        let mut export_body = result.as_object().cloned().unwrap_or_default();
        export_body.insert("schema".into(), json!(1));
        export_body.insert("backend".into(), json!("rust"));
        export_body.insert(
            "generated_at".into(),
            json!(now.format("%Y-%m-%dT%H:%M:%S").to_string()),
        );
        export_body.insert("terminal_window_days".into(), json!(30));
        write_atomic_json(&file, &Value::Object(export_body)).map_err(|_| storage_err())?;
        let display_path = {
            let text = file.to_string_lossy();
            if let Some(unc) = text.strip_prefix(r"\\?\UNC\") {
                format!(r"\\{unc}")
            } else {
                text.trim_start_matches(r"\\?\").to_owned()
            }
        };
        result["path"] = json!(display_path);
    }

    tx.commit().map_err(|_| storage_err())?;
    result["cleaned"] = json!(cleaned);
    result["deferred"] = json!(deferred);
    Ok((result, removed))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn policy_validation_rejects_invalid_bounds_and_coverage() {
        assert!(parse_policy(&json!({
            "history_days": 180,
            "success_log_days": 7,
            "failure_log_days": 30,
            "upload_days": 365
        }))
        .is_ok());
        assert!(parse_policy(&json!({
            "history_days": 10,
            "success_log_days": 7,
            "failure_log_days": 30,
            "upload_days": 365
        }))
        .is_err());
        assert!(parse_policy(&json!({
            "history_days": 0,
            "success_log_days": 1,
            "failure_log_days": 1,
            "upload_days": 1
        }))
        .is_err());
        assert!(parse_policy(&json!({"upload_days": 1})).is_err());
    }

    #[test]
    fn cleanup_deletes_expired_history_even_after_log_file_was_already_removed() {
        let dir = tempfile::tempdir().unwrap();
        let toolbox = dir.path().join(".toolbox");
        fs::create_dir_all(&toolbox).unwrap();
        let db_path = toolbox.join("task_history.sqlite3");
        let db = Connection::open(&db_path).unwrap();
        db.execute_batch(
            "PRAGMA user_version = 1;
             CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                pending_verification INTEGER NOT NULL DEFAULT 0,
                owner_pid INTEGER,
                finished_at TEXT,
                metadata TEXT NOT NULL
             );",
        )
        .unwrap();
        let deleted_log = dir
            .path()
            .join("logs")
            .join("runs")
            .join("20250101_000000_deadbeef.log");
        let meta = json!({"log_path": deleted_log.to_string_lossy()}).to_string();
        db.execute(
            "INSERT INTO tasks VALUES (?1, 'succeeded', 0, NULL, '2020-01-01T00:00:00', ?2)",
            params!["old-task", meta],
        )
        .unwrap();
        drop(db);

        let (res, removed) = maintain(dir.path(), &json!({"action": "clean"})).unwrap();
        assert_eq!(removed, vec!["old-task".to_string()]);
        assert_eq!(res["last_cleanup"]["history"], 1);
        assert_eq!(res["last_cleanup"]["skipped"], 0);
    }
}
