//! Existing spot/date XML policies, shared with native package patching.
use super::{attr, cell_regex, column, numeric_xml, position, row_regex, Result};
use regex::Regex;
use serde_json::Value;
use std::collections::HashMap;
use std::sync::OnceLock;

pub fn row_heights(source: &str, heights: &Value) -> Result<String> {
    let heights = heights.as_object().ok_or("invalid row heights")?;
    static HEIGHT: OnceLock<Regex> = OnceLock::new();
    let height_attr =
        HEIGHT.get_or_init(|| Regex::new(r#"\s+(?:ht|customHeight)\s*=\s*(?:"[^"]*"|'[^']*')"#).unwrap());
    let mut result = String::with_capacity(source.len());
    let mut end = 0;
    let mut updated = 0;
    for row in row_regex().find_iter(source) {
        let Some(height) = attr(row.as_str(), "r").and_then(|number| heights.get(&number)) else {
            continue;
        };
        let opening_end = row.as_str().find('>').ok_or("invalid worksheet row")? + row.start();
        let opening = &source[row.start()..opening_end];
        let attributes = height_attr.replace_all(opening.trim_end_matches('/'), "");
        result.push_str(&source[end..row.start()]);
        result.push_str(&attributes);
        if !height.is_null() {
            let height = height.as_f64().filter(|height| height.is_finite() && *height >= 0.0)
                .ok_or("invalid worksheet row height")?;
            result.push_str(&format!(r#" ht="{height}" customHeight="1""#));
        }
        if opening.ends_with('/') {
            result.push('/');
        }
        end = opening_end;
        updated += 1;
    }
    if updated != heights.len() {
        return Err("工作表缺少需要更新行高的日期行。".into());
    }
    result.push_str(&source[end..]);
    Ok(result)
}

fn row_range(text: &str, row: u32) -> Option<std::ops::Range<usize>> {
    let target = row.to_string();
    row_regex()
        .find_iter(text)
        .find(|m| attr(m.as_str(), "r").as_deref() == Some(target.as_str()))
        .map(|m| m.range())
}

fn build_prior_styles(text: &str) -> HashMap<u32, Vec<(u32, String)>> {
    let mut by_col: HashMap<u32, Vec<(u32, String)>> = HashMap::new();
    for m in cell_regex().find_iter(text) {
        let cell = m.as_str();
        if let Some(s) = attr(cell, "s") {
            if let Some(reference) = attr(cell, "r") {
                if let Ok((r, c)) = position(&reference) {
                    by_col.entry(c).or_default().push((r, s));
                }
            }
        }
    }
    for entries in by_col.values_mut() {
        entries.sort_unstable_by_key(|(r, _)| *r);
    }
    by_col
}

fn nearest(styles_by_col: &HashMap<u32, Vec<(u32, String)>>, col: u32, row: u32) -> Option<String> {
    let entries = styles_by_col.get(&col)?;
    let idx = entries.partition_point(|(r, _)| *r < row);
    if idx == 0 {
        None
    } else {
        Some(entries[idx - 1].1.clone())
    }
}

pub fn extend_dates(source: &str, dates: &Value) -> Result<String> {
    let mut dates: Vec<_> = dates
        .as_object()
        .ok_or("invalid dates")?
        .iter()
        .map(|(r, v)| Ok((r.parse::<u32>()?, v)))
        .collect::<Result<_>>()?;
    dates.sort_by_key(|(r, _)| *r);
    if dates.is_empty() {
        return Ok(source.into());
    }
    static MERGE_RE: OnceLock<Regex> = OnceLock::new();
    let merge_re = MERGE_RE.get_or_init(|| Regex::new(r#"<mergeCell\b[^>]*\bref="([^"]+)""#).unwrap());
    static ROW_ATTR_RE: OnceLock<Regex> = OnceLock::new();
    let row_attr_re = ROW_ATTR_RE.get_or_init(|| Regex::new(r#"\br="\d+""#).unwrap());
    static ROW_OPEN_RE: OnceLock<Regex> = OnceLock::new();
    let row_open_re = ROW_OPEN_RE.get_or_init(|| Regex::new(r"<row\b[^>]*>").unwrap());
    static DIM_RE: OnceLock<Regex> = OnceLock::new();
    let dim_re = DIM_RE.get_or_init(|| Regex::new(r#"<dimension\s+ref="([^"]+)""#).unwrap());

    let first = dates[0].0;
    for m in merge_re.captures_iter(source) {
        let (left, right) = m[1].split_once(':').unwrap_or((&m[1], &m[1]));
        let (top, col) = position(left)?;
        let (bottom, _) = position(right)?;
        if col <= 25 && dates.iter().any(|(r, _)| *r >= top && *r <= bottom) {
            return Err(format!("接续日期区域包含合并单元格 {}，停止写入。", &m[1]).into());
        }
    }
    let template = row_range(source, first.saturating_sub(1)).ok_or_else(|| {
        format!(
            "工作表 XML 未找到接续模板第 {} 行。",
            first.saturating_sub(1)
        )
    })?;
    let opening = source[template]
        .split('>')
        .next()
        .unwrap()
        .trim_end_matches('/')
        .to_string()
        + ">";
    let mut styles_by_col = build_prior_styles(source);
    let mut text = source.to_string();
    let cre = cell_regex();
    for (row, serial) in &dates {
        let existing = row_range(&text, *row);
        let mut raw = if let Some(r) = &existing {
            text[r.clone()].to_string()
        } else {
            row_attr_re
                .replacen(&opening, 1, format!("r=\"{}\"", row))
                .into_owned()
                + "</row>"
        };
        if raw.ends_with("/>") {
            raw = raw.trim_end_matches("/>").to_string() + "></row>";
        }
        let reference = format!("A{}", row);
        let cell = cre
            .find_iter(&raw)
            .find(|m| attr(m.as_str(), "r").as_deref() == Some(&reference))
            .map(|m| m.range());
        let style = cell
            .as_ref()
            .and_then(|r| attr(&raw[r.clone()], "s"))
            .or_else(|| nearest(&styles_by_col, 1, *row));
        if let Some(ref s) = style {
            let entries = styles_by_col.entry(1).or_default();
            let idx = entries.partition_point(|(r, _)| *r < *row);
            if entries.get(idx).map(|(r, _)| *r) == Some(*row) {
                entries[idx].1 = s.clone();
            } else {
                entries.insert(idx, (*row, s.clone()));
            }
        }
        let replacement = numeric_xml(&reference, serial, style.as_deref())?;
        if let Some(r) = cell {
            raw.replace_range(r, &replacement);
        } else {
            let end = raw.find('>').unwrap() + 1;
            raw.insert_str(end, &replacement);
        }
        for col in 2..26 {
            let reference = format!("{}{}", column(col), row);
            if !cre
                .find_iter(&raw)
                .any(|m| attr(m.as_str(), "r").as_deref() == Some(&reference))
            {
                if let Some(style) = nearest(&styles_by_col, col, *row) {
                    let entries = styles_by_col.entry(col).or_default();
                    let idx = entries.partition_point(|(r, _)| *r < *row);
                    entries.insert(idx, (*row, style.clone()));
                    insert_cell_ordered(
                        &mut raw,
                        col,
                        &format!("<c r=\"{}\" s=\"{}\"/>", reference, style),
                    )?;
                }
            }
        }
        if let Some(r) = existing {
            text.replace_range(r, &raw);
        } else {
            let next = row_open_re
                .find_iter(&text)
                .find(|m| {
                    attr(m.as_str(), "r")
                        .and_then(|r| r.parse::<u32>().ok())
                        .is_some_and(|r| r > *row)
                })
                .map(|m| m.start());
            let at = next
                .or_else(|| text.find("</sheetData>"))
                .ok_or("工作表 XML 缺少 sheetData 结束标记。")?;
            text.insert_str(at, &raw);
        }
    }
    if let Some(c) = dim_re.captures(&text) {
        let m = c.get(1).unwrap();
        let (left, right) = m
            .as_str()
            .split_once(':')
            .unwrap_or((m.as_str(), m.as_str()));
        let (minrow, mincol) = position(left)?;
        let (maxrow, maxcol) = position(right)?;
        let reference = format!(
            "{}{}:{}{}",
            column(mincol),
            minrow,
            column(maxcol.max(25)),
            maxrow.max(dates.last().unwrap().0)
        );
        text.replace_range(m.range(), &reference);
    }
    Ok(text)
}

fn insert_cell_ordered(row_xml: &mut String, col: u32, cell_xml: &str) -> Result<()> {
    let cre = cell_regex();
    let start = row_xml
        .find('>')
        .ok_or("工作表 XML 行标签格式无效。")?
        + 1;
    let stop = row_xml
        .rfind("</row>")
        .ok_or("工作表 XML 行结束标记缺失。")?;
    let mut insertion = stop;
    for m in cre.find_iter(&row_xml[start..stop]) {
        if let Some(r) = attr(m.as_str(), "r") {
            if position(&r)?.1 > col {
                insertion = start + m.start();
                break;
            }
        }
    }
    row_xml.insert_str(insertion, cell_xml);
    Ok(())
}

fn expand_spans(opening: &str, min_end_col: u32) -> String {
    static SPANS_RE: OnceLock<Regex> = OnceLock::new();
    let spans_re = SPANS_RE.get_or_init(|| Regex::new(r#"spans="(\d+):(\d+)""#).unwrap());
    if let Some(caps) = spans_re.captures(opening) {
        let start = caps.get(1).and_then(|m| m.as_str().parse::<u32>().ok()).unwrap_or(1);
        let end = caps
            .get(2)
            .and_then(|m| m.as_str().parse::<u32>().ok())
            .unwrap_or(min_end_col)
            .max(min_end_col);
        spans_re
            .replacen(opening, 1, format!("spans=\"{}:{}\"", start, end))
            .into_owned()
    } else if opening.contains("spans=\"") {
        opening.to_string()
    } else {
        format!(
            "{} spans=\"1:{}\">",
            opening.trim_end_matches('>'),
            min_end_col
        )
    }
}

pub fn spot_rows(source: &str, rows: &Value) -> Result<String> {
    let mut rows: Vec<_> = rows
        .as_object()
        .ok_or("invalid spot rows")?
        .iter()
        .map(|(r, v)| Ok((r.parse::<u32>()?, v)))
        .collect::<Result<_>>()?;
    rows.sort_by_key(|(r, _)| *r);
    if rows.is_empty() {
        return Ok(source.into());
    }
    let cre = cell_regex();
    let mut styles_by_col: Option<HashMap<u32, Vec<(u32, String)>>> = None;
    let mut text = source.to_string();
    for (row, values) in rows {
        let range =
            row_range(&text, row).ok_or_else(|| format!("工作表 XML 未找到第 {} 行。", row))?;
        let mut raw = text[range.clone()].to_string();
        if raw.ends_with("/>") {
            raw = raw.trim_end_matches("/>").to_string() + "></row>";
        }
        let values_arr = values.as_array().ok_or("invalid spot values")?;
        let max_written_col = (values_arr.len() as u32 + 1).max(25);
        let start = raw.find('>').ok_or("工作表 XML 行标签格式无效。")? + 1;
        let opening = expand_spans(&raw[..start], max_written_col);
        raw.replace_range(..start, &opening);
        for (offset, value) in values_arr.iter().enumerate() {
            let col = offset as u32 + 2;
            let reference = format!("{}{}", column(col), row);
            let cell = cre
                .find_iter(&raw)
                .find(|m| attr(m.as_str(), "r").as_deref() == Some(&reference))
                .map(|m| m.range());
            let style = if let Some(r) = &cell {
                attr(&raw[r.clone()], "s")
            } else {
                let map = styles_by_col.get_or_insert_with(|| build_prior_styles(&text));
                nearest(map, col, row)
            };
            let replacement = numeric_xml(&reference, value, style.as_deref())?;
            if let Some(r) = cell {
                raw.replace_range(r, &replacement);
            } else {
                insert_cell_ordered(&mut raw, col, &replacement)?;
            }
        }
        text.replace_range(range, &raw);
    }
    Ok(text)
}
