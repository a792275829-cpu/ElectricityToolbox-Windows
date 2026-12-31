//! Desktop filename/date rules. Each match request gets one fresh directory snapshot.
use super::{
    service_config::{expand, home, resolve},
    Config,
};
use chrono::{Datelike, Days, Local, NaiveDate as Date};
use regex::Regex;
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    fs,
    path::{Path, PathBuf},
    sync::OnceLock,
};
use unicode_normalization::UnicodeNormalization;

macro_rules! re {
    ($s:literal) => {{
        static RE: OnceLock<Regex> = OnceLock::new();
        RE.get_or_init(|| Regex::new($s).unwrap())
    }};
}
const BAD_DATE: &str = "请输入有效年月日，例如 2026-5-3 或 2026年5月3日。";

fn captured(c: regex::Captures<'_>) -> Option<Date> {
    let y = c[1].parse().ok()?;
    if y == 0 {
        return None;
    }
    Date::from_ymd_opt(y, c[2].parse().ok()?, c[3].parse().ok()?)
}

pub fn date(input: &str) -> Result<Date, String> {
    let normalized: String = input.nfkc().collect();
    let s = normalized.trim();
    let parts = re!(r"^([0-9]{4})年\s*([0-9]{1,2})月\s*([0-9]{1,2})日$")
        .captures(s)
        .or_else(|| re!(r"^([0-9]{4})([0-9]{2})([0-9]{2})$").captures(s))
        .or_else(|| {
            let sep = *s.as_bytes().get(4)?;
            if s.bytes().filter(|b| *b == sep).count() != 2 {
                return None;
            }
            re!(r"^([0-9]{4})[-/.]([0-9]{1,2})[-/.]([0-9]{1,2})$").captures(s)
        });
    parts.and_then(captured).ok_or_else(|| BAD_DATE.to_owned())
}
pub fn input_date(value: &Value) -> Result<Date, String> {
    match value {
        Value::String(s) => date(s),
        Value::Number(n) => date(&n.to_string()),
        _ => Err(BAD_DATE.into()),
    }
}
fn before(d: Date, n: u64) -> Result<Date, String> {
    d.checked_sub_days(Days::new(n))
        .filter(|d| d.year() > 0)
        .ok_or_else(|| BAD_DATE.into())
}
fn clearing(name: &str) -> Option<Date> {
    re!(r"(20\d{2})[.\-_/年](\d{1,2})[.\-_/月](\d{1,2})")
        .captures(name)
        .or_else(|| re!(r"(20\d{2})(\d{2})(\d{2})").captures(name))
        .and_then(captured)
}
pub fn review(day: Date) -> PathBuf {
    let next = day.succ_opt().unwrap();
    home()
        .join("Desktop")
        .join("复盘")
        .join(format!("{}-{}", next.month(), next.day()))
}
fn pdf_stamp(path: &Path) -> Option<String> {
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    let year = re!(r"(20\d{2})").captures(&name);
    let md = re!(r"[(（](\d{2})\.(\d{2})[)）]").captures(&name);
    let (y, d) = (year?, md?);
    Some(format!("{}{}{}", &y[1], &d[1], &d[2]))
}

fn selected(cfg: &Config, params: &Value) -> Result<PathBuf, String> {
    let raw = params["path"].as_str().ok_or("缺少文件路径")?;
    Ok(cfg.workspace.join(expand(raw)))
}

// Only a missing filename stamp calls for extracting text from PDF pages.
pub fn pdf_date(cfg: &Config, params: &Value) -> Result<Option<String>, String> {
    let path = selected(cfg, params)?;
    if !extension(&path, "pdf") || !path.is_file() {
        return Ok(Some(String::new()));
    }
    Ok(pdf_stamp(&path).map(|s| date(&s).map(|d| d.to_string()).unwrap_or_default()))
}

pub fn sheets(cfg: &Config, params: &Value) -> Result<Value, String> {
    let path = selected(cfg, params)?;
    if !["xlsx", "xlsm", "xltx", "xltm"]
        .iter()
        .any(|ext| extension(&path, ext))
    {
        return Err("请选择 .xlsx、.xlsm、.xltx 或 .xltm 工作簿。".into());
    }
    if !path.is_file() {
        return Err("找不到工作簿，请重新选择文件。".into());
    }
    super::service_books::names(&path)
}

pub fn pdf_output(path: &Path) -> PathBuf {
    let stamp = pdf_stamp(path).unwrap_or_else(|| {
        path.file_stem()
            .unwrap_or_default()
            .to_string_lossy()
            .into_owned()
    });
    path.with_file_name(format!("现货运行日报报价容量区间{stamp}.xlsx"))
}
pub fn extension(p: &Path, ext: &str) -> bool {
    p.extension().is_some_and(|s| s.eq_ignore_ascii_case(ext))
}
fn scan(directory: &Path, energy: bool) -> HashMap<Date, PathBuf> {
    let mut rows = HashMap::new();
    for entry in fs::read_dir(directory).into_iter().flatten().flatten() {
        let p = entry.path();
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if name.starts_with("~$")
            || if energy {
                !name.contains("能销") || !name.to_ascii_lowercase().contains(".xls")
            } else {
                !name.contains("出清情况") || !extension(&p, "xlsx")
            }
        {
            continue;
        }
        let Some(day) = clearing(&name) else { continue };
        let Ok(meta) = entry.metadata() else { continue };
        if !meta.is_file() {
            continue;
        }
        let Ok(modified) = meta.modified() else {
            continue;
        };
        if rows.get(&day).is_none_or(|(_, t)| modified > *t) {
            rows.insert(day, (p, modified));
        }
    }
    rows.into_iter().map(|(d, (p, _))| (d, p)).collect()
}
pub fn group_files(cfg: &Config, today: Date) -> Vec<PathBuf> {
    scan(
        &cfg.workspace
            .join("modules")
            .join("upload")
            .join("group_upload"),
        true,
    )
        .remove(&(today - Days::new(2)))
        .into_iter()
        .collect()
}
fn inspect(cfg: &Config, paths: &[PathBuf]) -> Result<Value, String> {
    if paths.len() > 2 {
        return Err("请选择一个能销数据文件，或同时选择一个省内数据和一个能销数据文件。".into());
    }
    let template = cfg
        .workspace
        .join("modules")
        .join("upload")
        .join("group_upload")
        .join("templates")
        .join("provincial_data_template.xlsx");
    let mut names = HashMap::new();
    let mut energy = None;
    for raw in paths {
        let path = resolve(cfg, raw);
        if !path.exists() {
            return Err(format!("文件不存在：{}", path.display()));
        }
        let name = path
            .file_name()
            .unwrap_or_default()
            .to_string_lossy()
            .into_owned();
        let kind = if path == template {
            "省内"
        } else {
            match (name.contains("能销"), name.contains("省内")) {
                (true, false) => "能销",
                (false, true) => "省内",
                (true, true) => return Err(format!("文件名同时匹配多个上传类型：{name}")),
                _ => {
                    return Err(format!(
                        "无法从文件名判断上传类型，请包含“省内”或“能销”：{name}"
                    ))
                }
            }
        };
        if names.insert(kind, name.clone()).is_some() {
            return Err(format!("同一类型文件只能选一个，重复类型：{kind}数据"));
        }
        if path == template {
            continue;
        }
        let stem = path.file_stem().unwrap_or_default().to_string_lossy();
        let c = re!(r"(20\d{2})([01]\d)([0-3]\d)")
            .captures(&stem)
            .or_else(|| re!(r"(20\d{2})[-_.年 ]([01]?\d)[-_.月 ]([0-3]?\d)").captures(&stem))
            .ok_or_else(|| format!("文件名里没有识别到日期：{name}"))?;
        let day = captured(c).ok_or(BAD_DATE)?;
        if kind == "能销" {
            energy = Some((path, day))
        }
    }
    let (p, d) =
        energy.ok_or("只选择一个文件时必须选择能销数据文件，省内数据会自动从内置模板生成。")?;
    if !names.contains_key("省内") {
        if !template.is_file() {
            return Err(format!(
                "内置省内模板不存在：{}，请修复安装。",
                template.display()
            ));
        }
        names.insert("省内", "provincial_data_template.xlsx".to_owned());
    }
    Ok(
        json!({"files":[p],"_summary":format!("已识别日期：{d}；目标省份：广东省"),"_selection":format!("省内数据：{}\n能销数据：{}",names["省内"],names["能销"])}),
    )
}
pub fn group(cfg: &Config, files: &[PathBuf]) -> Value {
    if files.is_empty() {
        return json!({"files":[]});
    }
    inspect(cfg, files).unwrap_or_else(
        |e| json!({"files":files,"_selection":"","_summary":format!("文件校验失败：{e}")}),
    )
}
pub fn matches(cfg: &Config, method: &str, p: &Value) -> Result<Value, String> {
    let today = Local::now().date_naive();
    let tool = match method {
        "ui.trade.match" => "trade-analysis",
        "ui.report.match" => "report",
        "ui.daily.context" => "daily",
        "ui.group.inspect" => {
            return Ok(group(
                cfg,
                &p["files"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|v| v.as_str().map(expand))
                    .collect::<Vec<_>>(),
            ))
        }
        _ => p["tool_id"].as_str().unwrap_or(""),
    };
    if tool == "group-upload" {
        return Ok(json!({"files":group_files(cfg,today)}));
    }
    let day = match tool {
        "trade-analysis" => today,
        "report" => input_date(&p["report_date"])?,
        "daily" if method == "ui.daily.context" => input_date(&p["date"])?,
        _ => return Err("该工具不支持自动匹配".into()),
    };
    let lookup = scan(&home().join("Downloads"), false);
    let mut result = json!({});
    if tool == "trade-analysis" {
        let dates = [day, before(day, 2)?];
        result["files"] = json!(dates
            .iter()
            .filter_map(|d| lookup.get(d))
            .collect::<Vec<_>>());
        if method == "ui.trade.match" {
            result["_match_rows"] = json!(dates.map(
                |d| json!({"date":d.to_string(),"path":lookup.get(&d).cloned().unwrap_or_default()})
            ));
        }
    } else if tool == "report" {
        let mut existing = json!({});
        for (key, n) in [
            ("online_workbook", 1),
            ("day_ahead_workbook", 0),
            ("daily_workbook", 2),
        ] {
            if let Some(path) = lookup.get(&before(day, n)?) {
                result[key] = json!(path)
            }
            if let Some(path) = p["paths"][key].as_str() {
                if let Some(d) = Path::new(path)
                    .file_name()
                    .and_then(|s| s.to_str())
                    .and_then(clearing)
                {
                    existing[key] = json!({"date":d.to_string(),"path":path});
                }
            }
        }
        if method == "ui.report.match" {
            return Ok(json!({"day":day.to_string(),"matched":result,"existing":existing}));
        }
    } else {
        let keys = ["d", "d1", "d2"];
        if p.get("files").is_some_and(|v| {
            v.as_object()
                .is_none_or(|obj| obj.keys().any(|k| !keys.contains(&k.as_str())))
        }) {
            return Err("清分文件须对应 D、D-1 或 D-2".into());
        }
        result = json!({"files":{},"dates":{},"review_dir":review(day)});
        for (n, key) in keys.iter().enumerate() {
            let d = before(day, n as u64)?;
            result["dates"][*key] = json!(d.to_string());
            let file = if let Some(s) = p["files"][*key].as_str().filter(|s| !s.is_empty()) {
                let file = resolve(cfg, &expand(s));
                let name = file.file_name().unwrap_or_default().to_string_lossy();
                if name.starts_with("~$") || !extension(&file, "xlsx") || !file.is_file() {
                    return Err(format!("{d}：请选择有效的清分 Excel"));
                }
                if clearing(&name) != Some(d) {
                    return Err(format!("{name}：文件名日期应为 {d}"));
                }
                file
            } else {
                lookup.get(&d).cloned().unwrap_or_default()
            };
            result["files"][*key] = json!(file);
        }
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_calendar_dates() {
        for x in [
            "２０２４／２／２９",
            "2024年 2月29日",
            "20240229",
            "2024.2.29",
        ] {
            assert_eq!(date(x).unwrap().to_string(), "2024-02-29")
        }
        for x in [
            "00000101",
            "2025-2-29",
            "2024/02-29",
            "2024-2-29x",
            "2024-13-1",
        ] {
            assert!(date(x).is_err())
        }
        assert_eq!(clearing("出清情况2026.11.10.xlsx"), date("20261110").ok());
        assert_eq!(clearing("出清情况2026.02.30.xlsx"), None);
        assert_eq!(
            before(date("20260101").unwrap(), 2).unwrap().to_string(),
            "2025-12-30"
        );
    }
}
