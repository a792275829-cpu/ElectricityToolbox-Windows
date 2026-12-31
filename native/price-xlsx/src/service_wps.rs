//! WPS desktop preferences only. The writer owns document inspection and recovery.
use super::{
    service_config::{expand, read, save},
    Config,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{collections::HashMap, fs, path::Path, sync::OnceLock};
mod legacy;
fn text(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}
fn rows(v: &Value) -> impl Iterator<Item = &Value> {
    v.as_array().into_iter().flatten().filter(|r| r.is_object())
}
fn document(row: &Value) -> Value {
    let regions: Vec<_> = rows(&row["regions"])
        .map(|r| {
            let mut region = json!({});
            for k in [
                "source_sheet",
                "source_start",
                "source_end",
                "target_sheet",
                "target_start",
                "target_end",
            ] {
                region[k] = json!(text(&r[k]))
            }
            region
        })
        .collect();
    let file = text(&row["local_file"]);
    let name = match text(&row["name"]).trim() {
        "" => Path::new(file)
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("未命名配置"),
        v => v,
    };
    json!({"name":name,"local_file":file,"source_type":if text(&row["source_type"]).trim()=="kdocs"{"kdocs"}else{"excel"},
        "source_url":text(&row["source_url"]),"kdocs_url":text(&row["kdocs_url"]),"regions":regions})
}
pub fn config(cfg: &Config, method: &str, p: &Value) -> Result<Value, String> {
    if matches!(method, "wps.import" | "wps.export") {
        return transfer(cfg, method, p);
    }
    let mut path = cfg
        .data_root()
        .join("modules")
        .join("upload")
        .join("wps_writer")
        .join("wps_excel_to_kdocs_config.json");
    if method == "wps.save" {
        if !p["config"]["configs"].is_array() {
            return Err("WPS 配置格式无效".into());
        }
        return save(&path, &p["config"]);
    }
    if !path.is_file() {
        path = cfg
            .workspace
            .join("modules")
        .join("upload")
        .join("wps_writer")
            .join("wps_excel_to_kdocs_config.defaults.json")
    }
    normalize(&read(&path)?)
}

fn normalize(v: &Value) -> Result<Value, String> {
    if !v.is_object() {
        return Err("WPS 配置格式无效".into());
    }
    let urls: Vec<_> = v["recent_urls"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|x| x.as_str().map(str::trim).filter(|s| !s.is_empty()))
        .collect();
    let documents: Vec<_> = if v["configs"].is_array() {
        rows(&v["configs"]).map(document).collect()
    } else {
        legacy::documents(v)?
    };
    let mut data = json!({"overwrite":true,"recent_urls":urls,
        "browser_mode":if text(&v["browser_mode"]).trim()=="cdp"{"cdp"}else{"managed_cdp"},
        "cdp_url":v["cdp_url"].as_str().filter(|s|!s.is_empty()).unwrap_or("http://127.0.0.1:9222"),
        "configs":documents});
    if let Some(titles) = v["document_titles"].as_object() {
        for (url, title) in titles {
            let (u, t) = (url.trim(), text(title).trim());
            if !u.is_empty() && !t.is_empty() {
                data["document_titles"][u] = json!(t)
            }
        }
    }
    Ok(data)
}
// A saved cookie file is never proof of a live login, so when present we still
// verify online via HTTP. When absent in default mode, we know immediately.
pub fn local_status(cfg: &Config, p: &Value) -> Result<Option<Value>, String> {
    let raw = p
        .get("config")
        .and_then(Value::as_str)
        .ok_or("WPS 配置格式无效")?;
    let settings = if raw.is_empty() {
        config(cfg, "wps.get", p)?
    } else {
        let v: Value = serde_json::from_str(raw).map_err(|_| "WPS 配置格式无效")?;
        normalize(&v)?
    };
    if settings["browser_mode"] != "cdp"
        && !cfg
            .data_root()
            .join("modules")
            .join("upload")
            .join("wps_writer")
            .join("wps-auth-state.json")
            .is_file()
    {
        return Ok(Some(
            json!({"state":"logged_out","message":"本机尚未登录，请点击“登录 WPS”。"}),
        ));
    }
    Ok(None)
}

const SCHEMA: &str = "wps_excel_to_kdocs_config_export";
fn portable(v: &Value) -> Result<Value, String> {
    let mut out = normalize(v)?;
    out["recent_urls"] = json!([]);
    out.as_object_mut().unwrap().remove("document_titles");
    for doc in out["configs"].as_array_mut().unwrap() {
        for key in ["source_url", "kdocs_url", "local_file"] {
            doc[key] = json!("");
        }
    }
    Ok(out)
}

fn transfer(cfg: &Config, method: &str, p: &Value) -> Result<Value, String> {
    let path = cfg.workspace.join(expand(text(&p["path"])));
    if !super::service_files::extension(&path, "json") {
        return Err("请选择 JSON 配置文件".into());
    }
    if method == "wps.import" {
        let bytes = fs::read(&path).map_err(|_| "无法读取配置文件，请检查路径和权限。")?;
        let v: Value =
            serde_json::from_slice(bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&bytes))
                .map_err(|_| "配置文件格式有误，无法读取。")?;
        if !v.is_object() {
            return Err("配置文件结构有误，请重新导出后再导入。".into());
        }
        if v["schema"] != SCHEMA {
            return Err("无法识别此配置文件，请选择由本工具导出的配置。".into());
        }
        if v["version"] != 1 {
            return Err("暂不支持此配置文件版本".into());
        }
        let out = portable(&v)?;
        if out["configs"] == json!([]) {
            return Err("配置文件中没有可导入的写入配置。".into());
        }
        return Ok(out);
    }
    let overwrite = p["overwrite"] == true;
    let exists = "输出文件已存在，请选择新的文件名";
    if !overwrite && path.exists() {
        return Err(exists.into());
    }
    let mut out = portable(&p["config"])?;
    out["schema"] = json!(SCHEMA);
    out["version"] = json!(1);
    out["exported_at"] = json!(chrono::Local::now().format("%Y-%m-%dT%H:%M:%S").to_string());
    let failed = "导出配置失败，请检查目录权限和磁盘空间。";
    let mut tmp =
        tempfile::NamedTempFile::new_in(path.parent().ok_or(failed)?).map_err(|_| failed)?;
    serde_json::to_writer_pretty(&mut tmp, &out).map_err(|_| failed)?;
    tmp.as_file().sync_all().map_err(|_| failed)?;
    if overwrite {
        tmp.persist(path)
    } else {
        tmp.persist_noclobber(path)
    }
    .map_err(|e| {
        if e.error.kind() == std::io::ErrorKind::AlreadyExists {
            exists
        } else {
            failed
        }
    })?;
    Ok(json!(true))
}

fn address(s: &str) -> Result<(u32, u32), &'static str> {
    static RE: OnceLock<regex::Regex> = OnceLock::new();
    let invalid = "请输入 A1 格式的单元格，例如 B2。";
    let s = s.trim().to_ascii_uppercase();
    let m = RE
        .get_or_init(|| regex::Regex::new(r"^\$?([A-Z]{1,3})\$?([0-9]+)$").unwrap())
        .captures(&s)
        .ok_or(invalid)?;
    let col = m[1]
        .bytes()
        .fold(0u32, |c, b| c * 26 + u32::from(b - b'A' + 1));
    let row = m[2]
        .parse::<u32>()
        .map_err(|_| "单元格超出 Excel 的 XFD1048576 范围。")?;
    if row == 0 {
        return Err(invalid);
    }
    Ok((row, col))
}
fn cell(s: &str) -> Result<(u32, u32), &'static str> {
    let (row, col) = address(s)?;
    if row > 1_048_576 || col > 16_384 {
        return Err("单元格超出 Excel 的 XFD1048576 范围。");
    }
    Ok((row, col))
}
pub fn region(p: &Value) -> Value {
    let mut errors = json!({});
    for side in ["source", "target"] {
        let sheet = format!("{side}_sheet");
        if text(&p[&sheet]).trim().is_empty() {
            errors[sheet] = json!("请填写工作表名称。")
        }
        let [start, end] = ["start", "end"].map(|suffix| {
            let k = format!("{side}_{suffix}");
            let result = cell(text(&p[&k]));
            if let Err(e) = result {
                errors[k] = json!(e)
            }
            result
        });
        if let (Ok((r, c)), Ok((y, x))) = (start, end) {
            if r > y || c > x {
                errors[format!("{side}_end")] = json!("结束单元格的行号和列都不能小于起始单元格。")
            }
        }
    }
    errors
}

/// Match Python's `json.dumps(value, sort_keys=True)` (default `ensure_ascii=True`).
fn python_json_ascii_string(s: &str, out: &mut String) {
    use std::fmt::Write;
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{0008}' => out.push_str("\\b"),
            '\u{000C}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c if (c as u32) <= 0x7E => out.push(c),
            c if (c as u32) <= 0xFFFF => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => {
                let mut buf = [0u16; 2];
                for unit in c.encode_utf16(&mut buf) {
                    let _ = write!(out, "\\u{:04x}", unit);
                }
            }
        }
    }
    out.push('"');
}

fn python_json_ascii(value: &Value, out: &mut String) {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => out.push_str(&n.to_string()),
        Value::String(s) => python_json_ascii_string(s, out),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                python_json_ascii(item, out);
            }
            out.push(']');
        }
        Value::Object(map) => {
            out.push('{');
            let mut keys: Vec<_> = map.keys().collect();
            keys.sort_unstable();
            for (i, key) in keys.into_iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                python_json_ascii_string(key, out);
                out.push_str(": ");
                python_json_ascii(&map[key], out);
            }
            out.push('}');
        }
    }
}

fn config_digest(value: &Value) -> String {
    let mut encoded = String::new();
    python_json_ascii(value, &mut encoded);
    format!("{:x}", Sha256::digest(encoded.as_bytes()))
}

fn is_truthy(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|v| v != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

pub fn recovery(cfg: &Config, p: &Value) -> Result<Value, String> {
    let path = cfg.data_root().join(".toolbox").join("wps-pending.json");
    let raw_pending = match fs::read_to_string(&path) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Value::Null),
        Err(e) => return Err(e.to_string()),
    };
    let mut pending: Value = serde_json::from_str(&raw_pending)
        .map_err(|_| "WPS 写入记录异常，请先人工核对目标表格。".to_owned())?;
    let Some(obj) = pending.as_object() else {
        return Err("WPS 写入记录异常，请先人工核对目标表格。".into());
    };
    if !is_truthy(obj.get("revision")) || !is_truthy(obj.get("targets")) {
        return Err("WPS 写入记录异常，请先人工核对目标表格。".into());
    }
    let normalized = normalize(p.get("config").unwrap_or(&Value::Null))?;
    let mut indexes: HashMap<String, Vec<usize>> = HashMap::new();
    if let Some(configs) = normalized["configs"].as_array() {
        for (index, row) in configs.iter().enumerate() {
            indexes.entry(config_digest(row)).or_default().push(index);
        }
    }
    let targets = pending["targets"]
        .as_array_mut()
        .ok_or("WPS 写入记录异常，请先人工核对目标表格。")?;
    for target in targets {
        let Some(tmap) = target.as_object_mut() else {
            return Err("WPS 写入记录异常，请先人工核对目标表格。".into());
        };
        let keys = tmap
            .remove("keys")
            .and_then(|v| v.as_array().cloned())
            .ok_or("WPS 写入记录异常，请先人工核对目标表格。")?;
        let mut matched: Vec<usize> = Vec::with_capacity(keys.len());
        let mut all_unique = true;
        for key in keys {
            let Some(k) = key.as_str() else {
                all_unique = false;
                break;
            };
            match indexes.get(k) {
                Some(list) if list.len() == 1 => matched.push(list[0]),
                _ => {
                    all_unique = false;
                    break;
                }
            }
        }
        tmap.insert(
            "indexes".into(),
            if all_unique { json!(matched) } else { json!([]) },
        );
    }
    Ok(pending)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_json_ascii_matches_python_sort_keys_digest() {
        let row = json!({
            "name": "配置 1",
            "local_file": "C:\\test\\a.xlsx",
            "source_type": "excel",
            "source_url": "",
            "kdocs_url": "https://www.kdocs.cn/l/abc",
            "regions": [{
                "source_sheet": "日报",
                "source_start": "A1",
                "source_end": "B2",
                "target_sheet": "目标",
                "target_start": "C3",
                "target_end": "D4"
            }]
        });
        let mut out = String::new();
        python_json_ascii(&row, &mut out);
        assert!(out.is_ascii());
        assert!(out.contains("\\u914d\\u7f6e 1"));
        assert!(out.contains("\"kdocs_url\": \"https://www.kdocs.cn/l/abc\""));
    }
}
