//! Group historical mappings in first-seen order without rewriting the saved file.
use super::{address, document, rows, text};
use serde_json::{json, Value};
use std::{collections::HashMap, path::Path};

fn a1(row: u32, mut col: u32) -> Result<String, String> {
    if !(1..=18278).contains(&col) {
        return Err("无效的列编号".into());
    }
    let mut name = String::new();
    while col > 0 {
        col -= 1;
        name.insert(0, (b'A' + (col % 26) as u8) as char);
        col /= 26;
    }
    Ok(format!("{name}{row}"))
}

fn convert(mapping: &Value) -> Result<Value, String> {
    let mut r = mapping.clone();
    let Some(range) = mapping.get("source_range") else {
        return Ok(r);
    };
    let needs_source = mapping.get("source_start").is_none() || mapping.get("source_end").is_none();
    let needs_end = text(&r["target_end"]).is_empty() && !text(&r["target_start"]).is_empty();
    if !needs_source && !needs_end {
        return Ok(r);
    }
    let s = text(range);
    let (start, end) = s.split_once(':').unwrap_or((s, s));
    let (row, col) = address(start)?;
    let (last, right) = address(end)?;
    if needs_source {
        r["source_start"] = json!(a1(row, col)?);
        r["source_end"] = json!(a1(last, right)?);
    }
    if needs_end {
        if last < row || right < col {
            return Err("结束单元格不能位于起始单元格的上方或左侧".into());
        }
        let (y, x) = address(text(&r["target_start"]))?;
        r["target_end"] = json!(a1(
            y.checked_add(last - row).ok_or("无效的行编号")?,
            x + (right - col)
        )?);
    }
    Ok(r)
}

pub(super) fn documents(v: &Value) -> Result<Vec<Value>, String> {
    let mut indices = HashMap::new();
    let mut docs = Vec::new();
    if v.get("mappings").is_some_and(|m| !m.is_array()) {
        return Err("WPS 配置格式无效".into());
    }
    for m in rows(&v["mappings"]) {
        let fallback = |key: &str, default: &str| {
            if text(&m[key]).is_empty() {
                text(&v[default])
            } else {
                text(&m[key])
            }
        };
        let file = fallback("local_file", "excel_path");
        let url = fallback("kdocs_url", "kdocs_url");
        let kind = m["source_type"].as_str().unwrap_or("excel");
        let source = text(&m["source_url"]);
        let i=*indices.entry((url,file,kind,source)).or_insert_with(||{
            let i=docs.len();
            let name=Path::new(file).file_stem().and_then(|s|s.to_str()).map(str::to_owned).unwrap_or_else(||format!("配置 {}",i+1));
            docs.push(json!({"name":name,"local_file":file,"kdocs_url":url,"source_type":kind,"source_url":source,"regions":[]}));
            i
        });
        docs[i]["regions"].as_array_mut().unwrap().push(convert(m)?);
    }
    Ok(docs.iter().map(document).collect())
}
