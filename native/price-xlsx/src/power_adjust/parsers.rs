//! Calamine-based Excel parsers and filename metadata helpers for Power Adjust Assistant.

use calamine::{Data, Range, Reader, open_workbook_auto};
use chrono::{Duration, NaiveDate};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{collections::BTreeMap, fs, path::Path, sync::OnceLock};

pub const DECL_SUFFIX: &str = "短期功率调整";

pub type HourlyMap = BTreeMap<String, [Option<f64>; 24]>;
pub type RevDays = BTreeMap<String, [Option<RevHour>; 24]>;

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct RevHour {
    pub r: Option<f64>,
    pub s: Option<f64>,
}

#[derive(Clone, Debug, Default)]
pub struct PriceData {
    pub da: HourlyMap,
    pub rt: HourlyMap,
    pub src: String,
    pub path: String,
}

#[derive(Clone, Debug)]
pub struct DeclInfo {
    pub path: String,
    pub date: Option<String>,
    pub point_count: usize,
    pub hour_count: usize,
    pub layout: String,
}

macro_rules! re {
    ($s:literal) => {{
        static RE: OnceLock<Regex> = OnceLock::new();
        RE.get_or_init(|| Regex::new($s).unwrap())
    }};
}

pub fn canonical_station(raw: &str) -> String {
    let s = raw.trim();
    if s.is_empty() {
        return String::new();
    }
    if s.contains("归湖") || s.contains("华归") {
        return "归湖".to_string();
    }
    if s.contains("鮀莲") {
        return "鮀莲".to_string();
    }
    if s.contains("海风") || s.contains("广澳海风") {
        return "海风".to_string();
    }
    s.to_string()
}

pub fn cell_to_f64(cell: &Data) -> Option<f64> {
    match cell {
        Data::Float(v) if v.is_finite() => Some(*v),
        Data::Int(v) => Some(*v as f64),
        Data::String(s) => s.trim().parse::<f64>().ok().filter(|v| v.is_finite()),
        _ => None,
    }
}

pub fn cell_to_string(cell: &Data) -> String {
    match cell {
        Data::Empty => String::new(),
        Data::String(s) => s.clone(),
        Data::Int(v) => v.to_string(),
        Data::Float(v) => {
            if v.fract() == 0.0 && v.abs() < 1e15 {
                format!("{}", *v as i64)
            } else {
                v.to_string()
            }
        }
        Data::Bool(b) => b.to_string(),
        Data::DateTime(dt) => {
            let f = dt.as_f64();
            if let Some(d) = excel_serial_to_date(f) {
                let frac = f.fract().abs();
                let secs = (frac * 86400.0).round() as u32 % 86400;
                format!(
                    "{d} {:02}:{:02}:{:02}",
                    secs / 3600,
                    (secs % 3600) / 60,
                    secs % 60
                )
            } else {
                f.to_string()
            }
        }
        Data::DateTimeIso(s) | Data::DurationIso(s) => s.clone(),
        Data::Error(_) => String::new(),
    }
}

fn excel_serial_to_date(serial: f64) -> Option<NaiveDate> {
    if !serial.is_finite() || serial < 1.0 || serial > 2_958_465.0 {
        return None;
    }
    let epoch = NaiveDate::from_ymd_opt(1899, 12, 30)?;
    let days = serial.floor() as i64;
    epoch.checked_add_signed(Duration::days(days))
}

pub fn parse_date_str(raw: &str) -> Option<NaiveDate> {
    let s = raw.trim();
    if s.is_empty() {
        return None;
    }
    // Trim time suffix if present (e.g. "2026-10-01 00:00:00" or "2026-10-01T00:00:00")
    let date_part = s.split([' ', 'T']).next().unwrap_or(s);
    if let Some(c) = re!(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?$").captures(date_part) {
        let y: i32 = c[1].parse().ok()?;
        let m: u32 = c[2].parse().ok()?;
        let d: u32 = c[3].parse().ok()?;
        return NaiveDate::from_ymd_opt(y, m, d);
    }
    if let Some(c) = re!(r"^(\d{4})(\d{2})(\d{2})$").captures(date_part) {
        let y: i32 = c[1].parse().ok()?;
        let m: u32 = c[2].parse().ok()?;
        let d: u32 = c[3].parse().ok()?;
        return NaiveDate::from_ymd_opt(y, m, d);
    }
    None
}

fn cell_to_date(cell: &Data) -> Option<NaiveDate> {
    match cell {
        Data::DateTime(dt) => excel_serial_to_date(dt.as_f64()),
        Data::Float(v) if *v >= 20000.0 => excel_serial_to_date(*v),
        Data::Int(v) if *v >= 20000 => excel_serial_to_date(*v as f64),
        Data::DateTimeIso(s) | Data::String(s) => parse_date_str(s),
        _ => None,
    }
}

pub fn str_to_hhmm(raw: &str) -> Option<String> {
    let s = raw.trim();
    if s.is_empty() {
        return None;
    }
    // Check datetime string "YYYY-MM-DD HH:MM(:SS)"
    if let Some(c) = re!(r"(?:^|\s|T)(\d{1,2}):(\d{1,2})(?::\d{1,2})?$").captures(s) {
        let h: u32 = c[1].parse().ok()?;
        let m: u32 = c[2].parse().ok()?;
        if h <= 24 && m < 60 {
            return Some(format!("{h:02}:{m:02}"));
        }
    }
    if let Some((a, b)) = s.split_once(':') {
        let h: i32 = a.trim().parse().ok()?;
        let m: i32 = b.split(':').next()?.trim().parse().ok()?;
        if (0..=24).contains(&h) && (0..60).contains(&m) {
            return Some(format!("{h:02}:{m:02}"));
        }
    }
    None
}

pub fn cell_to_hhmm(cell: &Data) -> Option<String> {
    match cell {
        Data::Empty | Data::Bool(_) | Data::Error(_) => None,
        Data::DateTime(dt) => {
            let frac = dt.as_f64().fract().abs();
            let total_mins = (frac * 1440.0).round() as u32 % 1440;
            Some(format!("{:02}:{:02}", total_mins / 60, total_mins % 60))
        }
        Data::Float(v) if v.is_finite() && *v >= 0.0 && *v < 1.0 => {
            let total_mins = (*v * 1440.0).round() as u32 % 1440;
            Some(format!("{:02}:{:02}", total_mins / 60, total_mins % 60))
        }
        Data::String(s) | Data::DateTimeIso(s) | Data::DurationIso(s) => str_to_hhmm(s),
        _ => None,
    }
}

fn range_dims(range: &Range<Data>) -> (u32, u32) {
    match range.end() {
        Some((er, ec)) => (er + 1, ec + 1),
        None => (0, 0),
    }
}

fn cell_at<'a>(range: &'a Range<Data>, r: u32, c: u32) -> &'a Data {
    static EMPTY: Data = Data::Empty;
    range.get_value((r, c)).unwrap_or(&EMPTY)
}

/// Parse short-term power adjustment declaration workbook (`.xls` / `.xlsx`).
pub fn parse_decl_file(path: &Path) -> Result<DeclInfo, String> {
    let mut wb = open_workbook_auto(path).map_err(|e| format!("无法打开申报表：{e}"))?;
    let first = wb
        .sheet_names()
        .first()
        .cloned()
        .ok_or_else(|| "申报表没有工作表".to_string())?;
    let range = wb
        .worksheet_range(&first)
        .map_err(|e| format!("读取申报表失败：{e}"))?;
    let (nrows, ncols) = range_dims(&range);

    let is_haifeng = ncols > 12 && cell_to_string(cell_at(&range, 0, 12)).contains("调整系数");
    let hour_col = if is_haifeng { 11 } else { 8 };
    Ok(DeclInfo {
        path: path.to_string_lossy().into_owned(),
        date: cell_to_date(cell_at(&range, 0, 0)).map(|day| day.to_string()),
        point_count: (1..nrows.min(97))
            .filter(|&row| cell_to_hhmm(cell_at(&range, row, 1)).is_some())
            .count(),
        hour_count: (1..nrows.min(25))
            .filter(|&row| cell_to_hhmm(cell_at(&range, row, hour_col)).is_some())
            .count(),
        layout: if is_haifeng { "haifeng" } else { "default" }.into(),
    })
}

/// Convert revenue hourly records (`r` / `s` prices) into `(da, rt)` hourly price maps.
pub fn revenue_to_price(days: &RevDays) -> (HourlyMap, HourlyMap) {
    let mut da = HourlyMap::new();
    let mut rt = HourlyMap::new();
    for (dk, hours) in days {
        let mut da_row = [None; 24];
        let mut rt_row = [None; 24];
        for h in 0..24 {
            if let Some(rec) = &hours[h] {
                da_row[h] = rec.r;
                rt_row[h] = rec.s;
            }
        }
        da.insert(dk.clone(), da_row);
        rt.insert(dk.clone(), rt_row);
    }
    (da, rt)
}

fn load_station_sheet(path: &Path) -> Result<(String, RevDays), String> {
    let mut book = open_workbook_auto(path).map_err(|_| "无法打开数据表，请保存并关闭 Excel")?;
    let company = book
        .sheet_names()
        .into_iter()
        .find(|name| matches!(name.as_str(), "归湖" | "鮀莲" | "海风"))
        .ok_or("找不到场站工作表")?;
    let range = book
        .worksheet_range(&company)
        .map_err(|_| "读取场站工作表失败")?;
    let mut rev = RevDays::new();
    for ((day, hour), [r, s, ..]) in station_rows(&range)? {
        let day = day.to_string();
        rev.entry(day.clone()).or_default()[hour] = Some(RevHour { r, s });
    }
    Ok((company, rev))
}

pub type StationRow = ((NaiveDate, usize), [Option<f64>; 6]);
pub const HEADERS: [&str; 8] = [
    "日期",
    "小时",
    "日前电价",
    "实时电价",
    "日前电量（万kWh）",
    "短期预测功率",
    "预测功率",
    "上网电量",
];

pub fn station_rows(range: &Range<Data>) -> Result<Vec<StationRow>, String> {
    let mut seen = std::collections::HashSet::new();
    let mut result = Vec::new();
    let mut rows = range.rows();
    if !rows
        .next()
        .unwrap_or_default()
        .iter()
        .map(cell_to_string)
        .eq(HEADERS)
    {
        return Err("数据表表头不匹配，请恢复原始列名和顺序".into());
    }
    for (i, row) in rows.enumerate() {
        if row.iter().all(|v| matches!(v, Data::Empty)) {
            continue;
        }
        let err = || format!("数据表第 {} 行无效，请检查日期、小时（0–23）和数值", i + 2);
        let day = NaiveDate::parse_from_str(
            cell_to_string(&row[0])
                .split_whitespace()
                .next()
                .unwrap_or(""),
            "%Y-%m-%d",
        )
        .map_err(|_| err())?;
        let hour = cell_to_f64(&row[1])
            .filter(|v| v.fract() == 0. && (0.0..24.0).contains(v))
            .ok_or_else(err)? as usize;
        if !seen.insert((day, hour)) {
            return Err(format!("数据表第 {} 行日期和小时重复", i + 2));
        }
        let read = |i: usize| match &row[i] {
            Data::Empty => Ok(None),
            v => cell_to_f64(v).map(Some).ok_or_else(err),
        };
        result.push((
            (day, hour),
            [read(2)?, read(3)?, read(4)?, read(5)?, read(6)?, read(7)?],
        ));
    }
    Ok(result)
}

/// Older installations still have JSON files until the next fetch.
pub fn load_fetch_data(path: &Path) -> Result<(String, RevDays), String> {
    if path.extension().is_some_and(|ext| ext == "xlsx") {
        return load_station_sheet(path);
    }
    let raw = fs::read_to_string(path).map_err(|e| format!("读取抓取数据失败：{e}"))?;
    let val: Value = serde_json::from_str(&raw).map_err(|e| format!("解析抓取数据失败：{e}"))?;
    let company = val["company"].as_str().unwrap_or("").to_string();

    let mut rev = RevDays::new();
    if let Some(days) = val["revenue"].as_object() {
        for (dk, hours_val) in days {
            let Some(hours_obj) = hours_val.as_object() else {
                continue;
            };
            let mut arr: [Option<RevHour>; 24] = std::array::from_fn(|_| None);
            for (hk, rec_val) in hours_obj {
                let Ok(h) = hk.parse::<usize>() else { continue };
                if h >= 24 {
                    continue;
                }
                let f = |k: &str| {
                    rec_val
                        .get(k)
                        .and_then(Value::as_f64)
                        .filter(|v| v.is_finite())
                };
                arr[h] = Some(RevHour {
                    r: f("r"),
                    s: f("s"),
                });
            }
            rev.insert(dk.clone(), arr);
        }
    }

    Ok((company, rev))
}

fn file_stem_str(filename: &str) -> String {
    Path::new(filename)
        .file_stem()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned()
}

pub fn parse_name_date(filename: &str) -> Option<NaiveDate> {
    let base = file_stem_str(filename);
    let trimmed = base.trim_start();
    if let Some(c) = re!(r"^(\d{4})[.\-_/年]?(\d{1,2})[.\-_/月]?(\d{1,2})").captures(trimmed) {
        if let (Ok(y), Ok(m), Ok(d)) = (c[1].parse(), c[2].parse(), c[3].parse()) {
            if let Some(dt) = NaiveDate::from_ymd_opt(y, m, d) {
                return Some(dt);
            }
        }
    }
    if let Some(c) = re!(r"^(\d{4})(\d{2})(\d{2})").captures(trimmed) {
        if let (Ok(y), Ok(m), Ok(d)) = (c[1].parse(), c[2].parse(), c[3].parse()) {
            return NaiveDate::from_ymd_opt(y, m, d);
        }
    }
    None
}

pub fn extract_decl_alias(filename: &str) -> Option<String> {
    let mut base = file_stem_str(filename);
    if let Some(c) = re!(r"^[^_]+_\d{14}_(.+)$").captures(&base) {
        base = c[1].to_string();
    }
    if let Some(idx) = base.find(DECL_SUFFIX) {
        if idx > 0 {
            base = base[..idx].to_string();
        }
    }
    let stripped = re!(r"^\d{4}[.\-]?\d{1,2}[.\-]?\d{1,2}").replace(&base, "");
    let alias = stripped.trim_matches(|c| matches!(c, ' ' | '.' | '-' | '_'));
    if alias.is_empty() {
        None
    } else {
        Some(alias.to_string())
    }
}

pub fn infer_company(filename: &str) -> String {
    let base = file_stem_str(filename);
    if let Some(c) = re!(r"[\d.\-]+([A-Za-z\u4e00-\u9fa5]{1,8}?)短期功率调整").captures(&base)
    {
        return c[1].to_string();
    }
    if let Some(c) = re!(r"[-（(]([A-Za-z0-9\u4e00-\u9fa5]{1,8})[）)]?$").captures(&base) {
        return c[1].to_string();
    }
    String::new()
}
