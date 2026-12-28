//! WPS desktop preferences only. The writer owns document inspection and recovery.
use super::{
    service_config::{expand, read, save},
    Config,
};
use serde_json::{json, Value};
use std::{fs, path::Path, sync::OnceLock};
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
        .join("wps自动")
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
            .join("wps自动")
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
// A profile is never proof of login. Existing sessions and external CDP must
// still be verified by the browser that owns them.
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
        && !cfg.data_root().join("wps自动/wps-browser-profile").is_dir()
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
