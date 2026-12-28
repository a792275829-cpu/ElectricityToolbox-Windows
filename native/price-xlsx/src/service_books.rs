//! Read-only desktop workbook queries. Cache small answers, never open handles.
use super::{service_files::extension, workspace::signature};
use calamine::{DataRef, DataType, Reader, Xlsx};
use chrono::NaiveDate;
use regex::Regex;
use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    fs::File,
    io::BufReader,
    os::windows::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    sync::{Mutex, OnceLock},
};
use windows_sys::Win32::Storage::FileSystem::{FILE_SHARE_DELETE, FILE_SHARE_READ};

#[derive(Clone, Copy, PartialEq)]
enum Query {
    Names,
    ReportDate,
}
struct Entry {
    path: PathBuf,
    identity: Value,
    query: Query,
    value: Value,
}

const READ_ERROR: &str = "工作簿无法读取，请检查文件格式、加密状态和读取权限。";
type Book<'a> = Xlsx<BufReader<&'a File>>;

fn inspect(path: &Path, query: Query) -> Result<Option<Value>, String> {
    static CACHE: OnceLock<Mutex<VecDeque<Entry>>> = OnceLock::new();
    let cache = CACHE.get_or_init(Default::default);
    // With an outstanding write handle NTFS timestamps can lag actual edits.
    // Still allow a read in that case, but never memoize or reuse the answer.
    let (file, before) = match File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ | FILE_SHARE_DELETE)
        .open(path)
    {
        Ok(file) => {
            let id = signature(&file);
            (file, id)
        }
        Err(_) => (File::open(path).map_err(|_| READ_ERROR)?, None),
    };
    if let Some(id) = &before {
        let mut entries = cache.lock().unwrap();
        if let Some(i) = entries
            .iter()
            .position(|e| e.query == query && e.path == path && e.identity == *id)
        {
            let hit = entries.remove(i).unwrap();
            let answer = hit.value.clone();
            entries.push_front(hit);
            return Ok(Some(answer));
        }
    }
    let mut book = match Book::new(BufReader::new(&file)) {
        Ok(book) => book,
        Err(_) if query == Query::ReportDate => return Ok(None),
        Err(_) => return Err(READ_ERROR.into()),
    };
    let answer = match query {
        Query::Names => Some(json!(book.sheet_names())),
        Query::ReportDate => read_day(&mut book, path)?.map(Value::String),
    };
    if let Some(id) = before {
        if signature(&file).as_ref() != Some(&id)
            || File::open(path).ok().and_then(|f| signature(&f)).as_ref() != Some(&id)
        {
            return Err("读取期间工作簿发生变化，请重新选择文件。".into());
        }
        if let Some(value) = &answer {
            if value.to_string().len() <= 64 * 1024 {
                let mut entries = cache.lock().unwrap();
                entries.retain(|e| e.path != path || (e.identity == id && e.query != query));
                entries.push_front(Entry {
                    path: path.to_owned(),
                    identity: id,
                    query,
                    value: value.clone(),
                });
                entries.truncate(32);
            }
        }
    }
    Ok(answer)
}

pub fn names(path: &Path) -> Result<Value, String> {
    inspect(path, Query::Names)?.ok_or_else(|| READ_ERROR.into())
}

pub fn report_date(path: &Path) -> Result<Option<Value>, String> {
    if !extension(path, "xlsx") || !path.is_file() {
        return Err(format!(
            "出清情况 Excel 不存在或格式不正确：{}",
            path.display()
        ));
    }
    match std::env::var("TOOLBOX_XLSX_BACKEND").as_deref() {
        Ok("python") => Ok(None),
        Ok("rust") => inspect(path, Query::ReportDate)?
            .map(Some)
            .ok_or_else(|| "Rust 无法识别此工作簿模板，请使用自动模式。".into()),
        _ => inspect(path, Query::ReportDate),
    }
}

fn text_date(s: &str) -> Option<NaiveDate> {
    static TEXT: OnceLock<Regex> = OnceLock::new();
    let c = TEXT
        .get_or_init(|| Regex::new(r"^([0-9]{4})([-/.])([0-9]{1,2})([-/.])([0-9]{1,2})$").unwrap())
        .captures(s.trim())?;
    if c[2] != c[4] || &c[1] == "0000" {
        return None;
    }
    NaiveDate::from_ymd_opt(c[1].parse().ok()?, c[3].parse().ok()?, c[5].parse().ok()?)
}

// None on the outside means the full parser must resolve the cell type.
fn cell_date(v: &DataRef<'_>) -> Option<Option<NaiveDate>> {
    match v {
        DataRef::DateTime(d) if !d.is_duration() => {
            if (0.0..1.0).contains(&d.as_f64()) {
                return Some(None);
            }
            if !(1.0..=2_958_465.).contains(&d.as_f64()) || d.as_f64() == 60. {
                return None;
            }
            let (y, m, day, ..) = d.to_ymd_hms_milli();
            NaiveDate::from_ymd_opt(y.into(), m.into(), day.into()).map(Some)
        }
        DataRef::DateTimeIso(_) | DataRef::DurationIso(_) => None,
        _ => Some(v.get_string().and_then(text_date)),
    }
}

// Mirror company_clearing_xlsx._select_report_sheet_light. Ambiguous templates,
// including merged benefit headers and legacy 快报 versions, need the full parser.
fn read_day(book: &mut Book<'_>, path: &Path) -> Result<Option<String>, String> {
    let names = book.sheet_names();
    let alias = !names.iter().any(|s| s == "新快报");
    if alias && !names.iter().any(|s| s == "新") {
        return Ok(None);
    }
    let Ok(mut cells) = book.worksheet_cells_reader(if alias { "新" } else { "新快报" }) else {
        return Ok(None);
    };
    let dimensions = cells.dimensions();
    if alias && dimensions.end.1 < 16 {
        return Ok(None);
    }
    let max_row = if alias { 200 } else { 7 };
    let mut dates = [Some(None); 3];
    let (mut day, mut realtime) = (false, false);
    loop {
        let cell = match cells.next_cell() {
            Ok(Some(c)) => c,
            Ok(None) => break,
            Err(_) => return Ok(None),
        };
        let (row, col) = cell.get_position();
        let row = row + 1;
        if row > max_row {
            break;
        }
        if col != 0 {
            continue;
        }
        let value = cell.get_value();
        if let Some(index) = [6, 2, 7].iter().position(|&r| r == row) {
            dates[index] = cell_date(value);
        }
        if let Some(text) = value.get_string() {
            if row == 4 {
                day = text.contains("日前简析") || text.contains("日前市场简析")
            }
            realtime |= text.contains("实时市场简析");
        }
        if row >= 7 && day && realtime {
            break;
        }
    }
    if alias && !(day && realtime) {
        return Ok(None);
    }
    for date in dates {
        match date {
            None => return Ok(None),
            Some(Some(d)) => return Ok(Some(d.to_string())),
            _ => {}
        }
    }
    static FILENAME: OnceLock<Regex> = OnceLock::new();
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    if let Some(c) = FILENAME
        .get_or_init(|| Regex::new(r"分公司([0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2})").unwrap())
        .captures(&name)
    {
        return Ok(text_date(&c[1]).map(|d| d.to_string()));
    }
    Err("无法从“新快报”工作表识别报告日期。".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn text_formats_do_not_accept_extra_filename_or_form_conventions() {
        for value in ["2024.2.29", "2024/02/29", " 2024-02-29 "] {
            assert_eq!(text_date(value), NaiveDate::from_ymd_opt(2024, 2, 29));
        }
        for value in [
            "2025.02.29",
            "2024-02/29",
            "2024年02月29日",
            "20240229",
            "0000-01-01",
        ] {
            assert_eq!(text_date(value), None);
        }
    }
}
