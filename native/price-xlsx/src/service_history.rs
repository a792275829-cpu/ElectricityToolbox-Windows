//! Version 1 of the shared Python/Rust task journal. No worker payloads or raw results.
use super::{active, parse_worker_error, redact, Task};
use chrono::{DateTime, Local, NaiveDateTime};
use rusqlite::{params, Connection, OptionalExtension, TransactionBehavior};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    path::Path,
    sync::{atomic::AtomicBool, Arc},
    time::Duration,
};

pub const LIMIT: usize = 50;
pub const UNAVAILABLE: &str = "无法核对任务历史，请检查磁盘和目录权限后重试。";
pub struct History(Connection);

pub enum SaveError {
    Busy,
    Storage,
}

impl From<rusqlite::Error> for SaveError {
    fn from(_: rusqlite::Error) -> Self {
        Self::Storage
    }
}

pub fn now() -> String {
    Local::now().format("%Y-%m-%dT%H:%M:%S%.6f").to_string()
}

fn timestamp(value: &Value) -> Option<String> {
    let raw = value.as_str()?;
    let parsed = NaiveDateTime::parse_from_str(raw, "%Y-%m-%dT%H:%M:%S%.f")
        .ok()
        .or_else(|| {
            DateTime::parse_from_rfc3339(raw)
                .ok()
                .map(|ts| ts.with_timezone(&Local).naive_local())
        })?;
    Some(parsed.format("%Y-%m-%dT%H:%M:%S%.6f").to_string())
}

// Match json.dumps(sort_keys=True, ensure_ascii=False), including default separators.
// Strings are serialized separately so embedded colons and commas stay untouched.
fn python_json(value: &Value) -> String {
    match value {
        Value::Object(map) => {
            let mut keys: Vec<_> = map.keys().collect();
            keys.sort_unstable();
            format!(
                "{{{}}}",
                keys.into_iter()
                    .map(|key| format!("{}: {}", json!(key), python_json(&map[key])))
                    .collect::<Vec<_>>()
                    .join(", ")
            )
        }
        Value::Array(items) => format!(
            "[{}]",
            items.iter().map(python_json).collect::<Vec<_>>().join(", ")
        ),
        Value::Number(n) if n.is_f64() => {
            let text = format!("{:?}", n.as_f64().unwrap());
            if let Some((mantissa, exp)) = text.split_once('e') {
                format!("{mantissa}e{:+03}", exp.parse::<i32>().unwrap())
            } else {
                text
            }
        }
        _ => value.to_string(),
    }
}

pub fn request_keys(request: &str, params: &Value) -> (String, String) {
    let payload = json!([
        params["tool_id"],
        params.get("action").unwrap_or(&json!("run")),
        params.get("values").unwrap_or(&json!({}))
    ]);
    (
        format!("{:x}", Sha256::digest(request.as_bytes())),
        format!("{:x}", Sha256::digest(python_json(&payload).as_bytes())),
    )
}

fn sensitive(value: &Value) -> bool {
    match value {
        Value::Object(map) => map.iter().any(|(k, v)| {
            let key = format!("{k}=\"value\"");
            matches!(
                k.to_lowercase().as_str(),
                "cookie" | "cookies" | "authorization" | "auth_state" | "api_key"
            ) || redact(&key) != key
                || sensitive(v)
        }),
        Value::Array(items) => items.iter().any(sensitive),
        Value::String(s) => redact(s) != *s,
        _ => false,
    }
}

// Re-check even imported replay parameters. Never trust an archived can_retry flag.
pub fn replay(tool: &str, action: &str, values: &Value) -> Value {
    if tool.is_empty()
        || action.is_empty()
        || !values.is_object()
        || matches!(action, "login" | "status" | "inspect")
        || matches!(tool, "wps-writer" | "private-batch-upload")
        || (action == "run"
            && (tool == "group-upload"
                || (tool == "summary-upload" && values["mode"] != "summary")
                || (tool == "daily-pdf-parser" && values["mode"] != "parse")))
        || sensitive(values)
    {
        return Value::Null;
    }
    json!({"tool_id":tool,"action":action,"values":values})
}

fn strings(raw: &Value) -> Vec<String> {
    raw.as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .map(redact)
        .collect()
}

fn metadata(task: &Task) -> Value {
    let v = &task.value;
    let clean = |k: &str| v[k].as_str().map(redact);
    let mut data = json!({
        "name":clean("name"),"source_page":clean("name"),"tool_id":clean("tool_id"),"action":clean("action"),
        "created_at":v["created_at"],"started_at":v["started_at"],
        "message":clean("message").unwrap_or_default().chars().take(4000).collect::<String>(),
        "outputs":strings(&v["outputs"]),"warnings":strings(&v["warnings"]),"log_path":clean("log_path"),
        "error_detail":parse_worker_error(&v["error_detail"].to_string()),
        "replay":if active(v) || v["pending_verification"]==true {&Value::Null} else {&task.replay}
    });
    if active(v) {
        data["not_started"] = json!(v["started_at"].is_null() && v["state"] == "created");
        data["owner_start"] = json!(process_identity(std::process::id()).ok().flatten());
    }
    data
}

fn restore(id: &str, state: &str, finished: &str, pending: bool, meta: &Value) -> Option<Task> {
    if id.is_empty() || !matches!(state, "succeeded" | "failed" | "cancelled") {
        return None;
    }
    let name = redact(meta["name"].as_str()?);
    let saved = &meta["replay"];
    let tool = redact(
        meta["tool_id"]
            .as_str()
            .or(saved["tool_id"].as_str())
            .unwrap_or(""),
    );
    let action = redact(
        meta["action"]
            .as_str()
            .or(saved["action"].as_str())
            .unwrap_or("run"),
    );
    let replay =
        if !pending && saved["tool_id"] == tool && saved.get("action").is_none_or(|a| a == &action)
        {
            replay(&tool, &action, &saved["values"])
        } else {
            Value::Null
        };
    let message = redact(meta["message"].as_str().unwrap_or(""));
    // Rebuild only the display fields understood by the GPUI history panel.
    let outputs = strings(&meta["outputs"]);
    let warnings = strings(&meta["warnings"]);
    let result = (state == "succeeded" && tool != "wps-writer")
        .then(|| json!({"message":message,"outputs":outputs,"warnings":warnings}));
    let value = json!({"id":id,"state":state,"finished_at":timestamp(&json!(finished))?,
        "name":name,"tool_id":tool,"action":action,"cancellable":false,"pending_verification":pending,
        "can_retry":state!="succeeded" && !replay.is_null(),"progress":null,"result":result,
        "created_at":timestamp(&meta["created_at"]),"started_at":timestamp(&meta["started_at"]),
        "message":message,"error":(state!="succeeded").then_some(&message),
        "error_detail":parse_worker_error(&meta["error_detail"].to_string()),
        "outputs":outputs,"warnings":warnings,
        "log_path":meta["log_path"].as_str().map(redact)});
    Some(Task {
        value,
        replay,
        cancelled: Arc::new(AtomicBool::new(false)),
        cooperative: false,
    })
}

fn row_task(row: &rusqlite::Row<'_>) -> Option<Task> {
    let meta: Value = serde_json::from_str(row.get_ref(4).ok()?.as_str().ok()?).ok()?;
    restore(
        &row.get::<_, String>(0).ok()?,
        &row.get::<_, String>(1).ok()?,
        &row.get::<_, String>(2).ok()?,
        row.get(3).ok()?,
        &meta,
    )
}

// Ok(None) means confirmed dead. An access error must never orphan a live job.
fn process_identity(pid: u32) -> Result<Option<u64>, ()> {
    use windows_sys::Win32::{
        Foundation::{
            CloseHandle, GetLastError, ERROR_INVALID_PARAMETER, FILETIME, WAIT_OBJECT_0,
            WAIT_TIMEOUT,
        },
        System::Threading::{
            GetProcessTimes, OpenProcess, WaitForSingleObject, PROCESS_QUERY_LIMITED_INFORMATION,
            PROCESS_SYNCHRONIZE,
        },
    };
    if pid == 0 {
        return Ok(None);
    }
    unsafe {
        let p = OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE,
            0,
            pid,
        );
        if p.is_null() {
            return if GetLastError() == ERROR_INVALID_PARAMETER {
                Ok(None)
            } else {
                Err(())
            };
        }
        let mut start = FILETIME::default();
        let result = match WaitForSingleObject(p, 0) {
            WAIT_OBJECT_0 => Ok(None),
            WAIT_TIMEOUT
                if GetProcessTimes(
                    p,
                    &mut start,
                    &mut FILETIME::default(),
                    &mut FILETIME::default(),
                    &mut FILETIME::default(),
                ) != 0 =>
            {
                Ok(Some(
                    (u64::from(start.dwHighDateTime) << 32) | u64::from(start.dwLowDateTime),
                ))
            }
            _ => Err(()),
        };
        CloseHandle(p);
        result
    }
}

fn recover(db: &Connection) -> rusqlite::Result<()> {
    let mut stmt =
        db.prepare("SELECT task_id, owner_pid, metadata FROM tasks WHERE finished_at IS NULL")?;
    let rows = stmt
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, Option<u32>>(1)?,
                row.get::<_, String>(2)?,
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    for (id, owner, raw) in rows {
        let mut meta = serde_json::from_str::<Value>(&raw)
            .ok()
            .filter(Value::is_object)
            .unwrap_or(json!({}));
        match process_identity(owner.unwrap_or(0)) {
            Err(()) => continue,
            Ok(Some(start))
                if meta["owner_start"]
                    .as_u64()
                    .is_none_or(|saved| saved == start) =>
            {
                continue
            }
            _ => {}
        }
        if !meta["name"].is_string() {
            meta["name"] = json!("中断任务");
        }
        let pending = meta["not_started"] != true;
        let state = if pending {
            meta["message"] = json!("上次任务意外中断，结果尚未确认。请先核对输出文件或目标系统。");
            meta["error_detail"] = json!({"code":"interrupted","stage":"recovery","tool_id":meta["tool_id"],"action":meta["action"]});
            "failed"
        } else {
            meta["message"] = json!("服务退出时任务尚未启动，已取消排队。");
            meta["replay"] = Value::Null;
            "cancelled"
        };
        let finished = now();
        let task =
            restore(&id, state, &finished, pending, &meta).ok_or(rusqlite::Error::InvalidQuery)?;
        db.execute("UPDATE tasks SET state=?, owner_pid=NULL, finished_at=?, pending_verification=?, metadata=? WHERE task_id=?",
            params![state,finished,pending,metadata(&task).to_string(),id])?;
    }
    Ok(())
}

fn import(db: &Connection, path: &Path) -> rusqlite::Result<()> {
    let bytes = match fs::read(path.with_extension("json")) {
        Ok(bytes) => bytes,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(_) => return Err(rusqlite::Error::InvalidQuery),
    };
    let Ok(records) = serde_json::from_slice::<Vec<Value>>(&bytes) else {
        return Ok(());
    };
    for meta in records {
        let Some(task) = restore(
            meta["task_id"].as_str().unwrap_or(""),
            meta["state"].as_str().unwrap_or(""),
            meta["finished_at"].as_str().unwrap_or(""),
            meta["pending_verification"] == true,
            &meta,
        ) else {
            continue;
        };
        let v = &task.value;
        db.execute("INSERT OR IGNORE INTO tasks (task_id,state,finished_at,pending_verification,metadata) VALUES (?,?,?,?,?)",
            params![v["id"].as_str(),v["state"].as_str(),v["finished_at"].as_str(),v["pending_verification"]==true,metadata(&task).to_string()])?;
    }
    Ok(())
}

impl History {
    pub fn open(path: &Path) -> rusqlite::Result<(Self, Vec<Task>)> {
        fs::create_dir_all(path.parent().unwrap())
            .map_err(|_| rusqlite::Error::InvalidPath(path.to_owned()))?;
        let mut db = Connection::open(path)?;
        db.busy_timeout(Duration::from_secs(2))?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        match tx.query_row("PRAGMA user_version", [], |r| r.get::<_, u32>(0))? {
            0 => {
                tx.execute_batch(
                    "CREATE TABLE tasks (
                    task_id TEXT PRIMARY KEY, state TEXT NOT NULL, owner_pid INTEGER,
                    finished_at TEXT, pending_verification INTEGER NOT NULL,
                    metadata TEXT NOT NULL, request_key TEXT UNIQUE, request_digest TEXT);
                    CREATE INDEX tasks_finished ON tasks(finished_at);
                    PRAGMA user_version=1;",
                )?;
                import(&tx, path)?;
            }
            1 => {}
            _ => return Err(rusqlite::Error::InvalidQuery),
        }
        recover(&tx)?;
        let mut tasks = Vec::new();
        {
            let mut stmt=tx.prepare("SELECT task_id,state,finished_at,pending_verification,metadata FROM tasks WHERE finished_at IS NOT NULL ORDER BY finished_at DESC,rowid DESC LIMIT ?")?;
            let mut rows = stmt.query([LIMIT])?;
            while let Some(row) = rows.next()? {
                if let Some(task) = row_task(row) {
                    tasks.push(task);
                }
            }
        }
        tx.commit()?;
        tasks.reverse();
        Ok((Self(db), tasks))
    }

    pub fn lookup(&self, key: &str, digest: &str) -> Result<Option<Task>, String> {
        let row=self.0.query_row("SELECT task_id,state,finished_at,pending_verification,metadata,request_digest FROM tasks WHERE request_key=?",[key],
            |row|Ok((row.get::<_,String>(5)?,row.get::<_,Option<String>>(2)?,row_task(row)))).optional().map_err(|_|UNAVAILABLE)?;
        match row {
            None => Ok(None),
            Some((prev, _, _)) if prev != digest => Err("同一请求标识不能用于不同参数".into()),
            Some((_, None, _)) => Err("该请求已有服务接收，请先核对原任务状态。".into()),
            Some((_, _, task)) => task.map(Some).ok_or_else(|| UNAVAILABLE.into()),
        }
    }

    pub fn page(&self, params: &Value) -> Result<Value, String> {
        let filter = params.get("filter").map_or(Some("all"), Value::as_str);
        let predicate = match filter {
            Some("all") => "1",
            Some("attention") => "(state='failed' OR pending_verification=1)",
            Some("pending") => "pending_verification=1",
            Some("succeeded") => "state='succeeded' AND pending_verification=0",
            Some("cancelled") => "state='cancelled' AND pending_verification=0",
            Some("unsuccessful") => "(state!='succeeded' OR pending_verification=1)",
            _ => return Err("任务筛选条件无效".into()),
        };
        let before = params
            .get("before")
            .map_or(Some(""), Value::as_str)
            .ok_or("任务游标无效")?;
        // Only constant predicates enter SQL. Rowid breaks ties between identical timestamps.
        let bound = if before.is_empty() {
            ""
        } else {
            "AND (finished_at,rowid) < (SELECT finished_at,rowid FROM tasks WHERE task_id=?1)"
        };
        let sql = format!(
            "SELECT task_id,state,finished_at,pending_verification,metadata
            FROM tasks WHERE finished_at IS NOT NULL AND {predicate} {bound}
            ORDER BY finished_at DESC,rowid DESC LIMIT 26"
        );
        let mut stmt = self.0.prepare(&sql).map_err(|_| UNAVAILABLE)?;
        let mut rows = stmt
            .query(rusqlite::params_from_iter(
                (!before.is_empty()).then_some(before),
            ))
            .map_err(|_| UNAVAILABLE)?;
        let mut items = Vec::new();
        let mut last = String::new();
        for _ in 0..25 {
            let Some(row) = rows.next().map_err(|_| UNAVAILABLE)? else {
                break;
            };
            last = row.get(0).map_err(|_| UNAVAILABLE)?;
            if let Some(mut task) = row_task(row) {
                task.value["can_retry"] = Value::Bool(false);
                items.push(task.value);
            }
        }
        let next = rows
            .next()
            .map_err(|_| UNAVAILABLE)?
            .is_some()
            .then_some(last);
        Ok(json!({"items":items, "next":next}))
    }

    pub fn log_path(&self, id: &str) -> Result<Option<String>, String> {
        self.0
            .query_row(
                "SELECT task_id,state,finished_at,pending_verification,metadata
            FROM tasks WHERE task_id=? AND finished_at IS NOT NULL",
                [id],
                |row| {
                    Ok(row_task(row).and_then(|t| t.value["log_path"].as_str().map(str::to_owned)))
                },
            )
            .optional()
            .map(Option::flatten)
            .map_err(|_| UNAVAILABLE.into())
    }

    pub fn has_unfinished(&self) -> Result<bool, String> {
        self.0
            .query_row(
                "SELECT EXISTS(SELECT 1 FROM tasks WHERE finished_at IS NULL)",
                [],
                |r| r.get(0),
            )
            .map_err(|_| UNAVAILABLE.into())
    }

    pub fn save(&mut self, task: &Task, request: Option<(&str, &str)>) -> Result<(), SaveError> {
        let tx = self
            .0
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        if tx.query_row("PRAGMA user_version", [], |r| r.get::<_, u32>(0))? != 1 {
            return Err(SaveError::Storage);
        }
        let v = &task.value;
        let pid = std::process::id();
        let data = metadata(task).to_string();
        if let Some((key, digest)) = request {
            // A disconnected host may still own an uninterruptible write. Check
            // inside the same IMMEDIATE transaction as the new reservation.
            let busy: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM tasks WHERE finished_at IS NULL
                AND (owner_pid IS NOT ? OR json_extract(metadata,'$.tool_id')=?))",
                params![pid, v["tool_id"].as_str()],
                |row| row.get(0),
            )?;
            if busy {
                return Err(SaveError::Busy);
            }
            tx.execute("INSERT INTO tasks (task_id,state,owner_pid,pending_verification,metadata,request_key,request_digest)
                VALUES (?, 'created', ?, 0, ?, ?, ?)",params![v["id"].as_str(),pid,data,key,digest])?;
        } else if tx.execute(
            "UPDATE tasks SET state=?,owner_pid=?,finished_at=?,pending_verification=?,metadata=?
            WHERE task_id=? AND owner_pid=? AND finished_at IS NULL",
            params![
                v["state"].as_str(),
                active(v).then_some(pid),
                v["finished_at"].as_str(),
                v["pending_verification"] == true,
                data,
                v["id"].as_str(),
                pid
            ],
        )? != 1
        {
            return Err(SaveError::Storage);
        }
        tx.commit()?;
        Ok(())
    }
}
