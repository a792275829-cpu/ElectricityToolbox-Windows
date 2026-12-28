//! Match three plant sheets by labels. Return the 24-hour results and recap
//! date column. A pipeline holding a styled book can supply its snapshot.
use calamine::{open_workbook, DataRef, Reader, Xlsx};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};

type Grid = BTreeMap<u32, BTreeMap<u32, Value>>;
type Error = Box<dyn std::error::Error>;
#[derive(Deserialize)]
struct Plant {
    name: String,
    units: Vec<(String, String, bool)>,
}
#[derive(Deserialize)]
struct Request {
    plants: Vec<Plant>,
    metrics: Vec<(String, String)>,
    sheets: Option<HashMap<String, Vec<(u32, u32, Value)>>>,
}

fn normal(value: &Value) -> String {
    value.as_str().unwrap_or("").split_whitespace().collect()
}
fn label(value: &Value) -> String {
    match value {
        Value::String(s) => s.trim().to_owned(),
        Value::Null | Value::Bool(false) => String::new(),
        Value::Bool(true) => "True".into(),
        Value::Number(n) if n.as_f64() == Some(0.) => String::new(),
        _ => value.to_string(),
    }
}
fn hour(value: &Value) -> String {
    let text = label(value);
    if let Some((h, "0" | "00")) = text.split_once(':') {
        if let Ok(n @ 0..=23) = h.trim().parse::<u32>() {
            return format!("{n}:00");
        }
    }
    text
}
fn number(v: &Value) -> Option<f64> {
    v.as_f64()
        .or_else(|| v.as_str()?.trim().parse::<f64>().ok())
        .filter(|n| n.is_finite())
}

fn disk_grid(path: &str, plants: &[Plant]) -> Result<HashMap<String, Grid>, Error> {
    let mut book: Xlsx<_> = open_workbook(path)?;
    let names = book.sheet_names();
    let mut result = HashMap::new();
    for plant in plants {
        if !names.contains(&plant.name) {
            continue;
        }
        let mut sheet = book.worksheet_cells_reader(&plant.name)?;
        let mut grid = Grid::new();
        let mut count = 0;
        while let Some(cell) = sheet.next_cell()? {
            let (row, col) = cell.get_position();
            let value = match cell.get_value() {
                DataRef::Empty => continue,
                DataRef::String(s) => json!(s),
                DataRef::SharedString(s) => json!(s),
                DataRef::Float(n)
                    if n.is_finite() && n.fract() == 0. && n.abs() < (1_u64 << 53) as f64 =>
                {
                    json!(*n as i64)
                }
                DataRef::Float(n) if n.is_finite() => json!(n),
                DataRef::Int(n) => json!(n),
                DataRef::Bool(b) => json!(b),
                DataRef::Error(e) => json!(e.to_string()),
                DataRef::DateTime(d) if !d.is_duration() && (0.0..1.0).contains(&d.as_f64()) => {
                    let millis = (d.as_f64() * 86_400_000.).round_ties_even() as u32;
                    if millis >= 86_400_000 {
                        return Err("unsupported end-of-day time".into());
                    }
                    json!(format!("{}:00", millis / 3_600_000))
                }
                DataRef::DateTime(_) if col != 0 => Value::Null,
                // A datetime in the hour column and ISO cells need the original
                // number format and openpyxl's data-only interpretation.
                _ => return Err("unsupported unit cell type".into()),
            };
            count += 1;
            if count > 500_000 {
                return Err("unit worksheet exceeds sparse reader limit".into());
            }
            grid.entry(row + 1).or_default().insert(col + 1, value);
        }
        result.insert(plant.name.clone(), grid);
    }
    Ok(result)
}

fn get(grid: &Grid, r: u32, c: u32) -> &Value {
    grid.get(&r)
        .and_then(|row| row.get(&c))
        .unwrap_or(&Value::Null)
}

fn plant_rows(plant: &Plant, grid: &Grid, metrics: &[(String, String)]) -> Result<Value, String> {
    let name = &plant.name;
    let mut blocks = HashMap::new();
    let mut title = String::new();
    let last = grid.keys().next_back().copied().unwrap_or_default();
    for (&row, values) in grid {
        let first = label(get(grid, row, 1))
            .split_whitespace()
            .collect::<String>();
        if first == "时刻" && row < last {
            let mut columns = BTreeMap::new();
            for (&column, v) in values {
                let header = normal(v);
                if let Some((_, field)) = metrics.iter().find(|(k, _)| k == &header) {
                    columns.insert(field, column);
                }
            }
            if columns.len() == metrics.len() {
                if title.is_empty() {
                    return Err(format!("{name}机组块缺少机组名称"));
                }
                if !title.contains("收益测算")
                    && blocks.insert(title.clone(), (row, columns)).is_some()
                {
                    return Err(format!("{name}{title}存在重复机组块"));
                }
            }
        }
        if !first.is_empty() {
            title = first
        }
    }

    let mut units = Vec::new();
    for (source, unit, optional) in &plant.units {
        let Some((header, columns)) = blocks.remove(source) else {
            if *optional {
                continue;
            }
            return Err(format!("{name}缺少机组块：{source}"));
        };
        let mut hours = Vec::with_capacity(24);
        let mut seen = HashSet::new();
        for offset in 0..24 {
            let row = header + 2 + offset;
            let expected = format!("{offset}:00");
            let actual = hour(get(grid, row, 1));
            if actual != expected {
                if seen.contains(&actual) {
                    return Err(format!("{name}{source}重复小时{actual}"));
                }
                let actual = if actual.is_empty() { "空" } else { &actual };
                return Err(format!(
                    "{name}{source}缺少小时{expected}（实际为{actual}）"
                ));
            }
            seen.insert(actual);
            let mut item = json!({"hour":expected});
            for (field, col) in &columns {
                item[field.as_str()] = json!(number(get(grid, row, *col)));
            }
            hours.push(item);
        }
        for (_, values) in grid.range(header + 26..) {
            let Some(v) = values.get(&1) else { continue };
            if normal(v) == "时刻" {
                break;
            }
            let extra = hour(v);
            if extra.contains(':') {
                let reason = if seen.contains(&extra) {
                    "重复"
                } else {
                    "额外"
                };
                return Err(format!("{name}{source}{reason}小时{extra}"));
            }
        }
        units.push(json!({"unit":unit,"source_unit":source,"hours":hours}));
    }
    if let Some(other) = blocks.keys().min() {
        return Err(format!("{name}存在未识别机组块：{other}"));
    }
    Ok(json!({"plant":name,"units":units}))
}

pub fn read(path: &str, payload: Value) -> Result<Value, Error> {
    let req: Request = serde_json::from_value(payload)?;
    let mut response = json!({"protocol":1});
    let mut grids = if let Some(sheets) = req.sheets {
        let mut grids = HashMap::new();
        for (name, cells) in sheets {
            let mut grid = Grid::new();
            for (row, col, v) in cells {
                if !(1..=1_048_576).contains(&row) || !(1..=16_384).contains(&col) {
                    return Err("invalid unit coordinate".into());
                }
                grid.entry(row).or_default().insert(col, v);
            }
            grids.insert(name, grid);
        }
        grids
    } else {
        // Keep formatted recap dates in the shared ValueWorkbook representation.
        // Only the date sheets need styles, never the three plant grids.
        use std::os::windows::fs::OpenOptionsExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_SHARE_READ;
        // A replacement between the two readers would mix different workbooks.
        let _snapshot = std::fs::File::options()
            .read(true)
            .share_mode(FILE_SHARE_READ)
            .open(path)?;
        response["dates"] = super::cells::recap_dates(path)?;
        disk_grid(path, &req.plants)?
    };
    let mut results = Vec::new();
    for plant in req.plants {
        let parsed = grids
            .remove(&plant.name)
            .ok_or_else(|| format!("实时机组 Excel 缺少电厂工作表：{}", plant.name))
            .and_then(|grid| plant_rows(&plant, &grid, &req.metrics));
        match parsed {
            Ok(value) => results.push(value),
            Err(message) => {
                // Input errors are final; they must never trigger an engine retry.
                response["validation_error"] = json!(message);
                return Ok(response);
            }
        }
    }
    response["plants"] = Value::Array(results);
    Ok(response)
}
