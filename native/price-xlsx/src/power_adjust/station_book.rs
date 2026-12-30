//! Build the editable sheet and the hidden online baseline in one pass per sheet.
use super::parsers::{HEADERS, StationRow, station_rows};
use calamine::{Reader, open_workbook_auto};
use chrono::{Datelike, NaiveDate};
use rust_xlsxwriter::{Format, FormatAlign, Workbook, XlsxError};
use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
};

type DataMap = BTreeMap<(NaiveDate, usize), [Option<f64>; 6]>;
const SOURCE: &str = "清能原值";

#[derive(serde::Deserialize)]
struct Request {
    station: String,
    existing: Option<PathBuf>,
    temp: PathBuf,
    rows: Vec<(String, usize, [Option<f64>; 6])>,
}

fn read_book(path: &Path, station: &str) -> Result<[Vec<StationRow>; 2], String> {
    let mut book =
        open_workbook_auto(path).map_err(|_| "无法打开数据表，请保存并关闭 Excel/WPS")?;
    let names = book.sheet_names();
    if names.len() != 2 || !names.iter().any(|n| n == station) || !names.iter().any(|n| n == SOURCE)
    {
        return Err("数据表场站或工作表名称不匹配，已停止更新。".into());
    }
    let mut read =
        |name: &str| station_rows(&book.worksheet_range(name).map_err(|_| "无法读取数据表")?);
    Ok([read(station)?, read(SOURCE)?])
}

fn write_book(req: &Request, visible: &DataMap, raw: &DataMap) -> Result<(), XlsxError> {
    let mut wb = Workbook::new();
    let header = Format::new()
        .set_font_name("微软雅黑")
        .set_bold()
        .set_font_color(0xffffff)
        .set_background_color(0x1b557a)
        .set_align(FormatAlign::Center);
    let styles = [0xffffff, 0xedf5fa, 0xffe7af].map(|color| {
        ["yyyy-mm-dd", "00", "0.00####"].map(|fmt| {
            Format::new()
                .set_background_color(color)
                .set_num_format(fmt)
        })
    });
    let epoch = NaiveDate::from_ymd_opt(1899, 12, 30).unwrap();
    for (name, rows) in [(req.station.as_str(), visible), (SOURCE, raw)] {
        let sheet = wb.add_worksheet();
        sheet
            .set_name(name)?
            .set_hidden(name == SOURCE)
            .set_screen_gridlines(false);
        sheet.set_freeze_panes(1, 2)?.set_row_height(0, 26)?;
        for (i, (label, width)) in HEADERS
            .iter()
            .zip([16, 9, 16, 16, 23, 18, 16, 16])
            .enumerate()
        {
            sheet
                .set_column_width(i as u16, width)?
                .write_string_with_format(0, i as u16, *label, &header)?;
        }
        for (index, (key, values)) in rows.iter().enumerate() {
            let row = index as u32 + 1;
            let (day, hour) = *key;
            let band = day.num_days_from_ce().rem_euclid(2) as usize;
            sheet.write_number_with_format(
                row,
                0,
                (day - epoch).num_days() as f64,
                &styles[band][0],
            )?;
            sheet.write_number_with_format(row, 1, hour as f64, &styles[band][1])?;
            let baseline = &raw[key];
            for (i, v) in values.iter().enumerate() {
                let fmt = &styles[if *v != baseline[i] { 2 } else { band }][2];
                let col = i as u16 + 2;
                match v {
                    Some(n) => sheet.write_number_with_format(row, col, *n, fmt)?,
                    None => sheet.write_blank(row, col, fmt)?,
                };
            }
        }
        if name != SOURCE {
            sheet.autofilter(0, 0, rows.len() as u32, 7)?;
        }
    }
    wb.save(&req.temp)
}

pub fn run() -> Result<(), String> {
    let mut req: Request =
        serde_json::from_reader(std::io::stdin().lock()).map_err(|_| "抓取数据格式无效")?;
    if !matches!(req.station.as_str(), "归湖" | "鮀莲" | "海风")
        || req.temp.extension().is_none_or(|ext| ext != "xlsx")
        || std::fs::metadata(&req.temp).map_or(true, |m| m.len() != 0)
    {
        return Err("场站或临时文件异常".into());
    }
    let mut raw = DataMap::new();
    let mut edits = Vec::new();
    if let Some(path) = &req.existing {
        let [current, original] = read_book(path, &req.station)?;
        raw.extend(original);
        for (key, values) in current {
            let baseline = raw.entry(key).or_default();
            for (i, value) in values.into_iter().enumerate() {
                if value.is_some() && value != baseline[i] {
                    edits.push((key, i, value));
                }
            }
        }
    }
    for (day, hour, values) in std::mem::take(&mut req.rows) {
        let date = NaiveDate::parse_from_str(&day, "%Y-%m-%d").map_err(|_| "日期无效")?;
        if hour >= 24 {
            return Err("小时无效".into());
        }
        let row = raw.entry((date, hour)).or_default();
        for (slot, new) in row.iter_mut().zip(values) {
            if new.is_some() {
                *slot = new;
            }
        }
    }
    let mut visible = raw.clone();
    for (key, i, value) in edits {
        visible.entry(key).or_default()[i] = value;
    }
    write_book(&req, &visible, &raw).map_err(|_| "无法写入数据表，请检查磁盘空间和权限")?;
    let actual = read_book(&req.temp, &req.station)?;
    for (sheet, expected) in actual.into_iter().zip([visible, raw]) {
        if !sheet.into_iter().eq(expected) {
            return Err("抓取数据表回读校验失败，已保留原文件。".into());
        }
    }
    Ok(())
}
