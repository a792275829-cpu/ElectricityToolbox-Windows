//! Decode selected WPS source cells in one pass through each worksheet.
use chrono::{Duration, NaiveDate, NaiveDateTime, NaiveTime, Timelike};
use quick_xml::{events::{BytesStart, Event}, Reader};
use regex::Regex;
use serde::Deserialize;
use serde_json::{json, Value};
use std::{collections::HashMap, fs::File, io::{BufRead, BufReader}, sync::LazyLock};
use zip::ZipArchive;

type Error = Box<dyn std::error::Error>;
const NS: &str = "http://schemas.openxmlformats.org/spreadsheetml/2006/main";
const DAY_MS: i64 = 86_400_000;

#[derive(Deserialize)]
struct Book {
    sheets: Vec<Sheet>,
    shared_strings: Option<String>,
    date_1904: bool,
}

#[derive(Deserialize)]
struct Sheet {
    member: String,
    ranges: Vec<[u32; 4]>,
    #[serde(default)]
    extra_ranges: Vec<[u32; 4]>,
}

fn attribute(element: &BytesStart<'_>, key: &[u8]) -> Result<Option<String>, Error> {
    for item in element.attributes() {
        let item = item?;
        if item.key.as_ref() == key {
            return Ok(Some(quick_xml::escape::unescape(std::str::from_utf8(&item.value)?)?.into_owned()));
        }
    }
    Ok(None)
}

fn standard_namespace(element: &BytesStart<'_>) -> Result<(), Error> {
    let name = element.name();
    let key = match name.as_ref().iter().position(|&byte| byte == b':').map(|index| &name.as_ref()[..index]) {
        Some(prefix) => [b"xmlns:".as_slice(), prefix].concat(),
        None => b"xmlns".to_vec(),
    };
    if attribute(element, &key)?.as_deref() != Some(NS) {
        return Err("unsupported SpreadsheetML namespace".into());
    }
    Ok(())
}

fn reference_text(reference: &quick_xml::events::BytesRef<'_>, value: &mut String) -> Result<(), Error> {
    if let Some(character) = reference.resolve_char_ref()? {
        value.push(character);
    } else {
        let name = reference.decode()?;
        value.push_str(quick_xml::escape::resolve_xml_entity(&name).ok_or("unsupported XML entity")?);
    }
    Ok(())
}

fn shared_strings(input: impl BufRead) -> Result<Vec<String>, Error> {
    let mut reader = Reader::from_reader(input);
    reader.config_mut().expand_empty_elements = true;
    let mut buffer = Vec::new();
    let mut strings = Vec::new();
    let mut current = String::new();
    let mut text = false;
    let mut phonetics = false;
    loop {
        buffer.clear();
        match reader.read_event_into(&mut buffer)? {
            Event::Start(tag) => match tag.local_name().as_ref() {
                b"sst" => standard_namespace(&tag)?,
                b"si" => current.clear(),
                b"rPh" => phonetics = true,
                b"t" => text = !phonetics,
                _ => (),
            },
            Event::End(tag) => match tag.local_name().as_ref() {
                b"t" => text = false,
                b"rPh" => phonetics = false,
                b"si" => strings.push(current.replace("x005F_", "")),
                _ => (),
            },
            Event::Text(value) if text => current.push_str(&value.xml_content(quick_xml::XmlVersion::Implicit1_0)?),
            Event::CData(value) if text => current.push_str(&value.xml_content(quick_xml::XmlVersion::Implicit1_0)?),
            Event::GeneralRef(value) if text => reference_text(&value, &mut current)?,
            Event::Eof => return Ok(strings),
            _ => (),
        }
    }
}

#[derive(Clone, Copy)]
enum Format { Number, Date, Duration }

static DATE_TOKEN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)[dmhys]").unwrap());
static STYLE_LITERAL: LazyLock<Regex> = LazyLock::new(|| Regex::new(r#""[^"]*"|\[[^\]]*\]"#).unwrap());
static DURATION_STYLE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\[(?:hh?|mm?|ss?)\]").unwrap());

fn number_format(id: u32, custom: &HashMap<u32, String>) -> Format {
    match id {
        14..=22 | 45 | 47 => Format::Date,
        46 => Format::Duration,
        164.. => {
            let Some(format) = custom.get(&id) else { return Format::Number };
            let first = format.split(';').next().unwrap_or("");
            let stripped = STYLE_LITERAL.replace_all(first, |captures: &regex::Captures| {
                let value = &captures[0];
                if matches!(value, "[h]" | "[hh]" | "[m]" | "[mm]" | "[s]" | "[ss]") {
                    value.to_owned()
                } else {
                    String::new()
                }
            });
            if !DATE_TOKEN.find_iter(&stripped).any(|hit| {
                hit.start() == 0 || !matches!(stripped.as_bytes()[hit.start() - 1], b'_' | b'\\')
            }) {
                Format::Number
            } else if DURATION_STYLE.is_match(first) {
                Format::Duration
            } else {
                Format::Date
            }
        }
        _ => Format::Number,
    }
}

fn styles(input: impl BufRead) -> Result<Vec<Format>, Error> {
    let mut reader = Reader::from_reader(input);
    reader.config_mut().expand_empty_elements = true;
    let mut buffer = Vec::new();
    let mut custom = HashMap::new();
    let mut ids = Vec::new();
    let mut cell_formats = false;
    loop {
        buffer.clear();
        match reader.read_event_into(&mut buffer)? {
            Event::Start(tag) => match tag.local_name().as_ref() {
                b"styleSheet" => standard_namespace(&tag)?,
                b"numFmt" => {
                    let id = attribute(&tag, b"numFmtId")?.ok_or("missing format id")?.parse()?;
                    custom.insert(id, attribute(&tag, b"formatCode")?.ok_or("missing format code")?);
                }
                b"cellXfs" => cell_formats = true,
                b"xf" if cell_formats => ids.push(attribute(&tag, b"numFmtId")?.unwrap_or_default().parse().unwrap_or(0)),
                _ => (),
            },
            Event::End(tag) if tag.local_name().as_ref() == b"cellXfs" => cell_formats = false,
            Event::Eof => return Ok(ids.into_iter().map(|id| number_format(id, &custom)).collect()),
            _ => (),
        }
    }
}

fn time_text(time: NaiveTime) -> String {
    if time.nanosecond() == 0 {
        time.format("%H:%M:%S").to_string()
    } else {
        time.format("%H:%M:%S%.6f").to_string()
    }
}

fn date_text(date: NaiveDateTime) -> String {
    format!("{} {}", date.date().format("%Y-%m-%d"), time_text(date.time()))
}

fn numeric_date(value: f64, date_1904: bool, duration: bool) -> Option<Value> {
    if !value.is_finite() {
        return None;
    }
    if duration {
        let micros = (value * DAY_MS as f64 * 1000.0).round_ties_even();
        if micros.abs() >= i64::MAX as f64 {
            return None;
        }
        let micros = micros as i64;
        let seconds = micros.div_euclid(1_000_000);
        let sub = micros.rem_euclid(1_000_000);
        return Some(json!({"duration_ms": seconds * 1_000 + (sub as f64 / 1_000.0).round_ties_even() as i64}));
    }
    let day = value.floor();
    let milliseconds = ((value - day) * DAY_MS as f64).round_ties_even() as i64;
    if (0.0..1.0).contains(&value) && milliseconds < DAY_MS {
        let time = NaiveTime::from_num_seconds_from_midnight_opt(
            (milliseconds / 1000) as u32, (milliseconds % 1000) as u32 * 1_000_000,
        )?;
        return Some(json!(time_text(time)));
    }
    let leap_adjustment = if !date_1904 && value > 0.0 && value < 60.0 { 1 } else { 0 };
    let epoch = if date_1904 { NaiveDate::from_ymd_opt(1904, 1, 1)? } else { NaiveDate::from_ymd_opt(1899, 12, 30)? };
    let date = epoch.and_hms_opt(0, 0, 0)?
        .checked_add_signed(Duration::try_days(day as i64)?.checked_add(&Duration::milliseconds(milliseconds))?)?
        .checked_add_signed(Duration::days(leap_adjustment))?;
    let year = date.date().format("%Y").to_string();
    if year.len() != 4 || year == "0000" {
        return None;
    }
    Some(json!(date_text(date)))
}

#[derive(Default)]
struct Cell {
    stored: Option<String>,
    inline: Option<String>,
    formula: bool,
}

fn read_cell(reader: &mut Reader<impl BufRead>, buffer: &mut Vec<u8>) -> Result<Cell, Error> {
    let mut cell = Cell::default();
    let mut capturing_value = false;
    let mut capturing_inline = false;
    let mut phonetics = false;
    loop {
        buffer.clear();
        let output = match reader.read_event_into(buffer)? {
            Event::Start(tag) => {
                match tag.local_name().as_ref() {
                    b"v" => { cell.stored = Some(String::new()); capturing_value = true; }
                    b"f" => cell.formula = true,
                    b"is" => cell.inline = Some(String::new()),
                    b"rPh" => phonetics = true,
                    b"t" => capturing_inline = cell.inline.is_some() && !phonetics,
                    _ => (),
                }
                continue;
            }
            Event::End(tag) => {
                match tag.local_name().as_ref() {
                    b"c" => return Ok(cell),
                    b"v" => capturing_value = false,
                    b"t" => capturing_inline = false,
                    b"rPh" => phonetics = false,
                    _ => (),
                }
                continue;
            }
            Event::Eof => return Err("incomplete worksheet cell".into()),
            event => event,
        };
        let sink = if capturing_value { cell.stored.as_mut() }
            else if capturing_inline { cell.inline.as_mut() }
            else { None };
        if let Some(value) = sink {
            match output {
                Event::Text(text) => value.push_str(&text.xml_content(quick_xml::XmlVersion::Implicit1_0)?),
                Event::CData(text) => value.push_str(&text.xml_content(quick_xml::XmlVersion::Implicit1_0)?),
                Event::GeneralRef(reference) => reference_text(&reference, value)?,
                _ => (),
            }
        }
    }
}

fn decode(cell: Cell, kind: &str, format: Format, strings: &[String], date_1904: bool) -> Result<Value, Error> {
    if kind == "inlineStr" {
        return Ok(json!(cell.inline));
    }
    let Some(value) = cell.stored else { return Ok(Value::Null) };
    if value.is_empty() {
        return Ok(if kind == "str" { json!("") } else { Value::Null });
    }
    Ok(match kind {
        "s" => json!(strings.get(value.trim().parse::<usize>()?).ok_or("invalid shared string index")?),
        "b" => json!(value.trim().parse::<i64>()? != 0),
        "str" | "e" => json!(value),
        // Strict OOXML ISO datetimes also use the same normalized Python API.
        "d" => json!({"iso_date": value}),
        "n" => match format {
            Format::Date | Format::Duration => numeric_date(value.trim().parse()?, date_1904,
                matches!(format, Format::Duration)).unwrap_or_else(|| json!("#VALUE!")),
            Format::Number => {
                let value = value.trim();
                if value.contains(['.', 'e', 'E']) {
                    let number = value.parse::<f64>()?;
                    if !number.is_finite() { return Err("non-finite numeric cell".into()); }
                    json!(number)
                } else if let Ok(number) = value.parse::<i64>() {
                    json!(number)
                } else if let Ok(number) = value.parse::<u64>() {
                    json!(number)
                } else {
                    json!({"integer": value})
                }
            }
        },
        _ => return Err("unsupported worksheet cell type".into()),
    })
}

fn contains(range: &[u32; 4], row: u32, column: u32) -> bool {
    range[0] <= column && column <= range[2] && range[1] <= row && row <= range[3]
}

fn select_sheet(input: impl BufRead, sheet: &Sheet, formats: &[Format], strings: &[String], date_1904: bool) -> Result<Value, Error> {
    let ranges: Vec<_> = sheet.ranges.iter().chain(&sheet.extra_ranges).collect();
    let max_row = ranges.iter().map(|range| range[3]).max().ok_or("empty worksheet selection")?;
    if ranges.iter().any(|&&[left, top, right, bottom]|
        left == 0 || top == 0 || right < left || bottom < top || right > 16_384 || bottom > 1_048_576) {
        return Err("unsupported worksheet selection".into());
    }
    let mut reader = Reader::from_reader(input);
    reader.config_mut().expand_empty_elements = true;
    let mut buffer = Vec::new();
    let mut skipped = Vec::new();
    let mut in_data = false;
    let mut in_row = false;
    let (mut row, mut column) = (0, 0);
    let mut cells = Vec::new();
    let mut missing = None;
    loop {
        buffer.clear();
        match reader.read_event_into(&mut buffer)? {
            Event::Start(element) => match element.local_name().as_ref() {
                b"worksheet" if !in_data => standard_namespace(&element)?,
                b"sheetData" => in_data = true,
                b"row" if in_data => {
                    let next = attribute(&element, b"r")?.map(|value| value.parse()).transpose()?.unwrap_or(row + 1);
                    if next <= row { return Err("nonsequential worksheet rows".into()); }
                    row = next;
                    if row > max_row { break; }
                    column = 0;
                    in_row = ranges.iter().any(|range| range[1] <= row && row <= range[3]);
                    if !in_row {
                        skipped.clear();
                        reader.read_to_end_into(element.name(), &mut skipped)?;
                    }
                }
                b"c" if in_row => {
                    let position = attribute(&element, b"r")?;
                    column = if let Some(position) = &position {
                        let (cell_row, cell_column) = super::cells::coordinate(position)?;
                        if cell_row != row { return Err("worksheet cell is outside its row".into()); }
                        cell_column
                    } else { column + 1 };
                    if !ranges.iter().any(|range| contains(range, row, column)) {
                        skipped.clear();
                        reader.read_to_end_into(element.name(), &mut skipped)?;
                        continue;
                    }
                    let kind = attribute(&element, b"t")?.unwrap_or_else(|| "n".to_owned());
                    let style = attribute(&element, b"s")?.map(|value| value.parse::<usize>()).transpose()?.unwrap_or(0);
                    let cell = read_cell(&mut reader, &mut skipped)?;
                    if cell.formula && cell.stored.as_deref().is_none_or(|value| value.is_empty() && kind != "str")
                        && sheet.ranges.iter().any(|range| contains(range, row, column)) {
                        missing.get_or_insert([row, column]);
                    }
                    let value = decode(cell, &kind, formats.get(style).copied().unwrap_or(Format::Number), strings, date_1904)?;
                    cells.push((row, column, value));
                }
                _ => (),
            },
            Event::End(element) => match element.local_name().as_ref() {
                b"sheetData" if in_data => break,
                b"row" => in_row = false,
                _ => (),
            },
            Event::Eof => return Err("missing worksheet data".into()),
            _ => (),
        }
    }
    Ok(json!({"last_row": row.min(max_row), "cells": cells, "missing": missing}))
}

pub fn read(path: &str, payload: Value) -> Result<Value, Error> {
    let book: Book = serde_json::from_value(payload)?;
    let mut archive = ZipArchive::new(File::open(path)?)?;
    let strings = if let Some(member) = book.shared_strings {
        shared_strings(BufReader::new(archive.by_name(&member)?))?
    } else { Vec::new() };
    let formats = if archive.file_names().any(|name| name == "xl/styles.xml") {
        styles(BufReader::new(archive.by_name("xl/styles.xml")?))?
    } else { Vec::new() };
    let mut result = Vec::with_capacity(book.sheets.len());
    for sheet in book.sheets {
        let input = BufReader::with_capacity(64 * 1024, archive.by_name(&sheet.member)?);
        result.push(select_sheet(input, &sheet, &formats, &strings, book.date_1904)?);
    }
    Ok(json!({"protocol": 1, "decoded": true, "sheets": result}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn custom_formats_distinguish_literal_durations_from_excel_dates() {
        let formats = HashMap::from([
            (164, r#"0.000 "[h]""#.to_owned()),
            (165, "[h]:mm:ss".to_owned()),
            (166, "[$-409]yyyy/mm/dd".to_owned()),
        ]);
        assert!(matches!(number_format(164, &formats), Format::Number));
        assert!(matches!(number_format(165, &formats), Format::Duration));
        assert!(matches!(number_format(166, &formats), Format::Date));
    }
}
