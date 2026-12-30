//! ZIP/XML workbook operations. Rendering/style objects remain Python adapters.
#[path = "workbook_patch.rs"]
mod patch;
#[path = "workbook_transaction.rs"]
mod transaction;
use quick_xml::{events::Event, Reader};
use regex::Regex;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashSet};
use std::fs::File;
use std::io::{BufReader, Read, Write};
use std::path::Path;
use std::sync::OnceLock;
pub use transaction::transaction_stdio;
use zip::{write::SimpleFileOptions, ZipArchive, ZipWriter};
type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

#[derive(Default, Clone)]
struct Node {
    name: String,
    attrs: BTreeMap<String, String>,
    text: String,
    children: Vec<Node>,
}
impl Node {
    fn attr(&self, k: &str) -> &str {
        self.attrs
            .get(k)
            .or_else(|| {
                if k.contains(':') {
                    let local = k.rsplit(':').next().unwrap();
                    self.attrs
                        .iter()
                        .find(|(key, _)| key.rsplit(':').next() == Some(local))
                        .map(|(_, v)| v)
                } else {
                    None
                }
            })
            .map(String::as_str)
            .unwrap_or("")
    }
    fn child(&self, name: &str) -> Option<&Node> {
        self.children.iter().find(|x| x.name == name)
    }
}
fn parse(xml: &str) -> Result<Node> {
    let mut reader = Reader::from_str(xml);
    let mut stack = vec![Node::default()];
    loop {
        let (e, empty) = match reader.read_event()? {
            Event::Start(e) => (e, false),
            Event::Empty(e) => (e, true),
            Event::End(_) => {
                if stack.len() < 2 {
                    return Err("unbalanced workbook XML".into());
                }
                let n = stack.pop().unwrap();
                stack.last_mut().unwrap().children.push(n);
                continue;
            }
            Event::Text(t) => {
                stack
                    .last_mut()
                    .unwrap()
                    .text
                    .push_str(&t.xml_content(quick_xml::XmlVersion::Implicit1_0)?);
                continue;
            }
            Event::CData(t) => {
                stack
                    .last_mut()
                    .unwrap()
                    .text
                    .push_str(&t.xml_content(quick_xml::XmlVersion::Implicit1_0)?);
                continue;
            }
            Event::GeneralRef(t) => {
                let name = t.decode()?;
                let escaped = format!("&{};", name);
                stack
                    .last_mut()
                    .unwrap()
                    .text
                    .push_str(&quick_xml::escape::unescape(&escaped)?);
                continue;
            }
            Event::Eof => break,
            _ => continue,
        };
        let name = String::from_utf8(e.local_name().as_ref().to_vec())?;
        let mut n = Node {
            name,
            ..Default::default()
        };
        for a in e.attributes() {
            let a = a?;
            n.attrs.insert(
                String::from_utf8(a.key.as_ref().to_vec())?,
                a.decoded_and_normalized_value(
                    quick_xml::XmlVersion::Implicit1_0,
                    reader.decoder(),
                )?
                .into_owned(),
            );
        }
        if empty {
            stack.last_mut().unwrap().children.push(n);
        } else {
            stack.push(n);
        }
    }
    if stack.len() != 1 {
        return Err("unclosed workbook XML".into());
    }
    stack
        .pop()
        .unwrap()
        .children
        .into_iter()
        .next()
        .ok_or_else(|| "empty workbook XML".into())
}
fn read_part(zip: &mut ZipArchive<File>, name: &str) -> Result<String> {
    let mut s = String::new();
    zip.by_name(name)?.read_to_string(&mut s)?;
    Ok(s)
}
fn optional_part(zip: &mut ZipArchive<File>, name: &str) -> Result<Option<String>> {
    match zip.by_name(name) {
        Ok(mut member) => {
            let mut text = String::new();
            member.read_to_string(&mut text)?;
            Ok(Some(text))
        }
        Err(zip::result::ZipError::FileNotFound) => Ok(None),
        Err(error) => Err(error.into()),
    }
}
fn paths(zip: &mut ZipArchive<File>) -> Result<(Value, bool)> {
    let book = parse(&read_part(zip, "xl/workbook.xml")?)?;
    let rels = parse(&read_part(zip, "xl/_rels/workbook.xml.rels")?)?;
    let mut result = Vec::new();
    if let Some(sheets) = book.child("sheets") {
        for sheet in &sheets.children {
            let relation = rels
                .children
                .iter()
                .find(|r| r.attr("Id") == sheet.attr("r:id"));
            if let Some(r) = relation {
                if r.attr("Type").contains("chartsheet") {
                    continue;
                }
                let target = r.attr("Target").trim_start_matches('/');
                let path = if target.starts_with("xl/") {
                    target.to_owned()
                } else {
                    format!("xl/{}", target)
                };
                result.push(json!({"name":sheet.attr("name"),"path":path}));
            }
        }
    }
    let epoch1904 = book
        .child("workbookPr")
        .is_some_and(|p| ["1", "true"].contains(&p.attr("date1904")));
    Ok((json!(result), epoch1904))
}
fn position(s: &str) -> Result<(u32, u32)> {
    let mut col = 0u32;
    let mut row = String::new();
    for c in s.chars() {
        if c.is_ascii_alphabetic() {
            col = col * 26 + c.to_ascii_uppercase() as u32 - 'A' as u32 + 1
        } else {
            row.push(c);
        }
    }
    Ok((row.parse()?, col))
}
fn column(mut n: u32) -> String {
    let mut out = String::new();
    while n > 0 {
        n -= 1;
        out.insert(0, (b'A' + (n % 26) as u8) as char);
        n /= 26;
    }
    out
}
fn translate(formula: &str, from: &str, to: &str) -> Result<String> {
    let (fr, fc) = position(from)?;
    let (tr, tc) = position(to)?;
    static EXPRESSION_RE: OnceLock<Regex> = OnceLock::new();
    let expression = EXPRESSION_RE.get_or_init(|| {
        Regex::new(
            r"(?i)\$?[A-Z]{1,3}:\$?[A-Z]{1,3}|\$?[1-9][0-9]*:\$?[1-9][0-9]*|\$?[A-Z]{1,3}\$?[1-9][0-9]*",
        )
        .unwrap()
    });
    // Quoted sheet names, strings and structured-reference brackets are names,
    // not A1 references. Keep them byte-identical while translating operands.
    static STRINGS_RE: OnceLock<Regex> = OnceLock::new();
    let strings = STRINGS_RE
        .get_or_init(|| Regex::new(r#""(?:[^"]|"")*"|'(?:[^']|'')*'"#).unwrap());
    let mut literals: Vec<_> = strings.find_iter(formula).map(|m| m.range()).collect();
    let mut bracket_start = None;
    let mut depth = 0;
    for (index, ch) in formula.char_indices() {
        if literals.iter().any(|r| r.contains(&index)) {
            continue;
        }
        if ch == '[' {
            if depth == 0 {
                bracket_start = Some(index)
            }
            depth += 1;
        } else if ch == ']' && depth > 0 {
            depth -= 1;
            if depth == 0 {
                literals.push(bracket_start.take().unwrap()..index + 1);
            }
        }
    }
    let shifted_column = |part: &str| -> Result<String> {
        let absolute = part.starts_with('$');
        if absolute {
            return Ok(part.to_string());
        }
        let (_, n) = position(&format!("{}1", part))?;
        let n = n as i64 + tc as i64 - fc as i64;
        if n < 1 {
            return Err("Formula out of range".into());
        }
        Ok(column(n as u32))
    };
    let shifted_row = |part: &str| -> Result<String> {
        let absolute = part.starts_with('$');
        let n = part.trim_start_matches('$').parse::<i64>()?;
        let n = if absolute {
            n
        } else {
            n + tr as i64 - fr as i64
        };
        if n < 1 {
            return Err("Formula out of range".into());
        }
        Ok(format!("{}{}", if absolute { "$" } else { "" }, n))
    };
    let mut output = String::new();
    let mut end = 0;
    for m in expression.find_iter(formula) {
        if literals.iter().any(|r| r.contains(&m.start())) {
            continue;
        }
        let boundary = |c: char| c.is_alphanumeric() || c == '_' || c == '.';
        if formula[..m.start()]
            .chars()
            .next_back()
            .is_some_and(boundary)
            || formula[m.end()..]
                .chars()
                .next()
                .is_some_and(|c| boundary(c) || c == '(' || c == '!')
        {
            continue;
        }
        let reference = m.as_str();
        let translated = if let Some((left, right)) = reference.split_once(':') {
            if left.chars().any(|c| c.is_ascii_alphabetic()) {
                format!("{}:{}", shifted_column(left)?, shifted_column(right)?)
            } else {
                format!("{}:{}", shifted_row(left)?, shifted_row(right)?)
            }
        } else {
            let index = reference.find(|c: char| c.is_ascii_digit()).unwrap();
            let mut col_end = index;
            if reference[..index].ends_with('$') {
                col_end -= 1;
            }
            format!(
                "{}{}",
                shifted_column(&reference[..col_end])?,
                shifted_row(&reference[col_end..])?
            )
        };
        output.push_str(&formula[end..m.start()]);
        output.push_str(&translated);
        end = m.end();
    }
    output.push_str(&formula[end..]);
    Ok(output)
}
fn inspect(payload: &Value) -> Result<Value> {
    let mut zip = ZipArchive::new(File::open(payload["path"].as_str().ok_or("missing path")?)?)?;
    let (descriptors, epoch1904) = paths(&mut zip)?;
    let styles = optional_part(&mut zip, "xl/styles.xml")?.unwrap_or_default();
    let style_count = if styles.is_empty() {
        1
    } else {
        let mut reader = Reader::from_str(&styles);
        let mut in_cell_xfs = false;
        let mut count = 0usize;
        loop {
            match reader.read_event()? {
                Event::Start(ref e) => match e.local_name().as_ref() {
                    b"cellXfs" => in_cell_xfs = true,
                    b"xf" if in_cell_xfs => count += 1,
                    _ => {}
                },
                Event::Empty(ref e) => {
                    if in_cell_xfs && e.local_name().as_ref() == b"xf" {
                        count += 1;
                    }
                }
                Event::End(ref e) => {
                    if e.local_name().as_ref() == b"cellXfs" {
                        break;
                    }
                }
                Event::Eof => break,
                _ => {}
            }
        }
        count.max(1)
    };
    let strings = stream_shared_strings(&mut zip)?;
    let selected: HashSet<&str> = payload["selected_sheets"]
        .as_array()
        .ok_or("missing selected sheets")?
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let columns: HashSet<u32> = payload["columns"]
        .as_array()
        .ok_or("missing columns")?
        .iter()
        .filter_map(Value::as_u64)
        .filter_map(|v| u32::try_from(v).ok())
        .collect();
    let capture_cache = payload["capture_cache"] != false;
    let has_requests = !payload["requests"].is_null();
    let mut out = Vec::new();
    for descriptor in descriptors.as_array().unwrap() {
        let name = descriptor["name"].as_str().unwrap();
        let part = descriptor["path"].as_str().unwrap();
        let member = zip.by_name(part).map_err(|_| "工作表部件缺失")?;
        let mut reader = Reader::from_reader(BufReader::with_capacity(65536, member));
        let mut buf = Vec::with_capacity(4096);
        if !selected.contains(name) {
            loop {
                buf.clear();
                match reader.read_event_into(&mut buf)? {
                    Event::Start(ref e) | Event::Empty(ref e) => {
                        if e.local_name().as_ref() == b"mergeCell" {
                            return Ok(json!({"unsupported":"非月份工作表含合并样式"}));
                        }
                    }
                    Event::Eof => break,
                    _ => {}
                }
            }
            continue;
        }
        let sheet_requests: Option<HashSet<(u32, u32)>> = if has_requests {
            Some(
                payload["requests"][name]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|v| {
                        let a = v.as_array()?;
                        Some((a.first()?.as_u64()? as u32, a.get(1)?.as_u64()? as u32))
                    })
                    .collect(),
            )
        } else {
            None
        };
        let mut cells = Vec::new();
        let mut cached = Vec::new();
        let mut all_styles: Vec<(u32, u32, u32)> = Vec::new();
        let mut merges: Vec<Value> = Vec::new();
        let mut merge_corners: HashSet<(u32, u32)> = HashSet::new();
        let mut shared: BTreeMap<String, (String, String)> = BTreeMap::new();
        let mut max_row: u32 = 0;
        let mut row_counter: u32 = 0;
        let mut col_counter: u32 = 0;
        let mut in_sheet_data = false;
        let mut in_cell = false;
        let mut cell_r: u32 = 0;
        let mut cell_c: u32 = 0;
        let mut cell_style: u32 = 0;
        let mut cell_kind = String::new();
        let mut need_val = false;
        let mut want_include = false;
        let mut want_cache = false;
        let mut in_v = false;
        let mut in_f = false;
        let mut has_f = false;
        let mut f_type = String::new();
        let mut f_si = String::new();
        let mut f_attrs: BTreeMap<String, String> = BTreeMap::new();
        let mut in_is = false;
        let mut in_rph = false;
        let mut in_t = false;
        let mut v_text = String::new();
        let mut f_text = String::new();
        let mut is_text = String::new();
        loop {
            buf.clear();
            let ev = reader.read_event_into(&mut buf)?;
            match ev {
                Event::Start(ref e) | Event::Empty(ref e) => {
                    let is_empty = matches!(ev, Event::Empty(_));
                    match e.local_name().as_ref() {
                        b"sheetData" => in_sheet_data = !is_empty,
                        b"row" if in_sheet_data => {
                            let mut parsed_r = None;
                            for a in e.attributes() {
                                let a = a?;
                                if a.key.as_ref() == b"r" {
                                    parsed_r = Some(std::str::from_utf8(&a.value)?.parse::<u32>()?);
                                    break;
                                }
                            }
                            row_counter = parsed_r.unwrap_or(row_counter + 1);
                            col_counter = 0;
                        }
                        b"c" if in_sheet_data => {
                            let mut parsed_pos = None;
                            let mut style_raw: Option<String> = None;
                            cell_kind.clear();
                            for a in e.attributes() {
                                let a = a?;
                                match a.key.as_ref() {
                                    b"r" => {
                                        parsed_pos = Some(position(std::str::from_utf8(&a.value)?)?);
                                    }
                                    b"t" => {
                                        cell_kind.push_str(std::str::from_utf8(&a.value)?);
                                    }
                                    b"s" => {
                                        style_raw = Some(std::str::from_utf8(&a.value)?.to_string());
                                    }
                                    _ => {}
                                }
                            }
                            let (r, c) = parsed_pos.unwrap_or((row_counter, col_counter + 1));
                            col_counter = c;
                            max_row = max_row.max(r);
                            let style = match style_raw {
                                None => 0,
                                Some(ref raw) => {
                                    let index = raw.parse::<u32>().map_err(|_| {
                                        format!(
                                            "工作表 {} 的单元格 {}{} 样式编号无效：{}",
                                            name,
                                            column(c),
                                            r,
                                            raw
                                        )
                                    })?;
                                    if index as usize >= style_count {
                                        return Err(format!(
                                            "工作表 {} 的单元格 {}{} 样式编号无效：{}",
                                            name,
                                            column(c),
                                            r,
                                            raw
                                        )
                                        .into());
                                    }
                                    index
                                }
                            };
                            all_styles.push((r, c, style));
                            let inc = columns.contains(&c)
                                && sheet_requests
                                    .as_ref()
                                    .map_or(true, |rs| rs.contains(&(r, c)));
                            let cc = capture_cache && c == 1;
                            if is_empty {
                                if inc {
                                    cells.push(json!({"row":r,"column":c,"style":style,"value":Value::Null,"kind":cell_kind}));
                                }
                                if cc {
                                    cached.push(json!({"row":r,"column":c,"style":style,"value":Value::Null,"kind":cell_kind}));
                                }
                            } else {
                                in_cell = true;
                                cell_r = r;
                                cell_c = c;
                                cell_style = style;
                                want_include = inc;
                                want_cache = cc;
                                need_val = inc || cc;
                                has_f = false;
                                f_type.clear();
                                f_si.clear();
                                f_attrs.clear();
                                v_text.clear();
                                f_text.clear();
                                is_text.clear();
                            }
                        }
                        b"v" if in_cell && need_val => {
                            if !is_empty {
                                in_v = true;
                            }
                        }
                        b"f" if in_cell => {
                            has_f = true;
                            f_type.clear();
                            f_si.clear();
                            f_attrs.clear();
                            for a in e.attributes() {
                                let a = a?;
                                let k = String::from_utf8(a.key.as_ref().to_vec())?;
                                let v = a
                                    .decoded_and_normalized_value(
                                        quick_xml::XmlVersion::Implicit1_0,
                                        reader.decoder(),
                                    )?
                                    .into_owned();
                                if k == "t" {
                                    f_type = v.clone();
                                } else if k == "si" {
                                    f_si = v.clone();
                                }
                                f_attrs.insert(k, v);
                            }
                            if !is_empty {
                                in_f = true;
                            }
                        }
                        b"is" if in_cell && need_val => {
                            if !is_empty {
                                in_is = true;
                            }
                        }
                        b"rPh" if in_is => {
                            if !is_empty {
                                in_rph = true;
                            }
                        }
                        b"t" if in_is && !in_rph => {
                            if !is_empty {
                                in_t = true;
                            }
                        }
                        b"mergeCell" => {
                            for a in e.attributes() {
                                let a = a?;
                                if a.key.as_ref() == b"ref" {
                                    let r = std::str::from_utf8(&a.value)?;
                                    if let Some((start, end)) = r.split_once(':') {
                                        if let (Ok(p1), Ok(p2)) = (position(start), position(end)) {
                                            merge_corners.insert(p1);
                                            merge_corners.insert(p2);
                                        }
                                    } else if let Ok(p1) = position(r) {
                                        merge_corners.insert(p1);
                                    }
                                    merges.push(json!(r));
                                    break;
                                }
                            }
                        }
                        _ => {}
                    }
                }
                Event::End(ref e) => match e.local_name().as_ref() {
                    b"sheetData" => in_sheet_data = false,
                    b"c" if in_cell => {
                        in_cell = false;
                        in_v = false;
                        in_f = false;
                        in_is = false;
                        in_rph = false;
                        in_t = false;
                        // Register shared formula master even if this cell is unselected.
                        if has_f && f_type == "shared" && !f_text.is_empty() {
                            let coord = format!("{}{}", column(cell_c), cell_r);
                            shared.insert(f_si.clone(), (coord, f_text.clone()));
                        }
                        if want_include || want_cache {
                            let raw = scalar_from_xml(&cell_kind, &v_text, &is_text, &strings)?;
                            if want_include {
                                let (value, kind) = if has_f {
                                    let val = if f_type == "shared" {
                                        if !f_text.is_empty() {
                                            json!(format!("={}", f_text))
                                        } else if let Some((origin, text)) = shared.get(&f_si) {
                                            let coord = format!("{}{}", column(cell_c), cell_r);
                                            json!(format!("={}", translate(text, origin, &coord)?))
                                        } else {
                                            json!("=")
                                        }
                                    } else if f_type == "array" || f_type == "dataTable" {
                                        json!({"formula_type": f_type, "text": format!("={}", f_text), "attributes": f_attrs})
                                    } else {
                                        json!(format!("={}", f_text))
                                    };
                                    (val, "f")
                                } else {
                                    (raw.clone(), cell_kind.as_str())
                                };
                                cells.push(json!({"row":cell_r,"column":cell_c,"style":cell_style,"value":value,"kind":kind}));
                            }
                            if want_cache {
                                cached.push(json!({"row":cell_r,"column":cell_c,"style":cell_style,"value":raw,"kind":cell_kind}));
                            }
                        }
                    }
                    b"v" => in_v = false,
                    b"f" => in_f = false,
                    b"is" => {
                        in_is = false;
                        in_rph = false;
                        in_t = false;
                    }
                    b"rPh" => in_rph = false,
                    b"t" => in_t = false,
                    _ => {}
                },
                ev @ (Event::Text(_) | Event::CData(_) | Event::GeneralRef(_)) if in_cell => {
                    if in_v {
                        decode_xml_text(&mut v_text, &ev, &reader)?;
                    } else if in_f {
                        decode_xml_text(&mut f_text, &ev, &reader)?;
                    } else if in_t {
                        decode_xml_text(&mut is_text, &ev, &reader)?;
                    }
                }
                Event::Eof => break,
                _ => {}
            }
        }
        let row_styles: Vec<Value> = if merge_corners.is_empty() {
            Vec::new()
        } else {
            all_styles
                .into_iter()
                .filter(|(r, c, _)| merge_corners.contains(&(*r, *c)))
                .map(|(r, c, s)| json!([r, c, s]))
                .collect()
        };
        out.push(json!({"name":name,"cells":cells,"cached":cached,"max_row":max_row,"merges":merges,"row_styles":row_styles}));
    }
    Ok(json!({"epoch1904":epoch1904,"styles_xml":styles,"sheets":out}))
}

fn cell_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"(?s)<c\b[^>]*?(?:/>|>.*?</c>)"#).unwrap())
}
fn row_regex() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"(?s)<row\b[^>]*?(?:/>|>.*?</row>)"#).unwrap())
}
fn attr(xml: &str, key: &str) -> Option<String> {
    // Fast zero-regex XML attribute scan on the opening tag (equivalent to `\bkey="([^"]*)"`).
    let tag_end = xml.find('>').unwrap_or(xml.len());
    let head = &xml[..tag_end];
    let bytes = head.as_bytes();
    let kbytes = key.as_bytes();
    let klen = kbytes.len();
    let mut i = 0usize;
    while i + klen + 2 <= bytes.len() {
        if let Some(pos) = head[i..].find(key) {
            let start = i + pos;
            let prev_ok = start == 0 || {
                let b = bytes[start - 1];
                !(b.is_ascii_alphanumeric() || b == b'_')
            };
            let after = start + klen;
            if prev_ok && bytes.get(after) == Some(&b'=') && bytes.get(after + 1) == Some(&b'"') {
                let val_start = after + 2;
                if let Some(rel_end) = head[val_start..].find('"') {
                    return Some(head[val_start..val_start + rel_end].to_string());
                }
                return None;
            }
            i = start + 1;
        } else {
            break;
        }
    }
    None
}
fn numeric_xml(reference: &str, value: &Value, style: Option<&str>) -> Result<String> {
    if value.is_object() {
        let explicit = value
            .get("style_id")
            .and_then(Value::as_u64)
            .map(|s| s.to_string());
        let style = explicit.as_deref().or(style);
        let style = style.map(|s| format!(" s=\"{}\"", s)).unwrap_or_default();
        let raw = value["value"]
            .as_str()
            .map(str::to_string)
            .unwrap_or_else(|| value["value"].to_string());
        let opening = format!("<c r=\"{}\"{}", reference, style);
        return Ok(match value["kind"].as_str().ok_or("missing cell kind")? {
            "n" => {
                if !raw.parse::<f64>()?.is_finite() {
                    return Err("数值必须有限".into());
                }
                format!("{}><v>{}</v></c>", opening, raw)
            }
            "b" => format!(
                "{} t=\"b\"><v>{}</v></c>",
                opening,
                if value["value"] == true || value["value"] == 1 || value["value"] == "1" {
                    1
                } else {
                    0
                }
            ),
            "inlineStr" => format!(
                "{} t=\"inlineStr\"><is><t{}>{}</t></is></c>",
                opening,
                if raw.trim() != raw {
                    " xml:space=\"preserve\""
                } else {
                    ""
                },
                quick_xml::escape::partial_escape(&raw)
            ),
            "f" => format!(
                "{}><f>{}</f><v></v></c>",
                opening,
                quick_xml::escape::partial_escape(raw.strip_prefix('=').unwrap_or(&raw))
            ),
            "null" => format!("{}/>", opening),
            _ => return Err("unsupported typed workbook cell".into()),
        });
    }
    // Python supplies .15g strings, preserving its exact numeric lexical policy.
    let number = value
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| value.to_string());
    if !number.parse::<f64>()?.is_finite() {
        return Err("数值必须有限".into());
    }
    Ok(format!(
        "<c r=\"{}\"{}><v>{}</v></c>",
        reference,
        style.map(|s| format!(" s=\"{}\"", s)).unwrap_or_default(),
        number
    ))
}
fn expand_shared(source: &str, changes: &serde_json::Map<String, Value>) -> Result<String> {
    let regex = cell_regex();
    let mut masters = BTreeMap::new();
    for m in regex.find_iter(source) {
        let cell = m.as_str();
        let node = parse(cell)?;
        if let Some(f) = node.child("f") {
            if f.attr("t") == "shared" && !f.text.is_empty() {
                masters.insert(
                    f.attr("si").to_string(),
                    (node.attr("r").to_string(), f.text.clone()),
                );
            }
        }
    }
    let replaced: BTreeSet<_> = masters
        .iter()
        .filter(|(_, (origin, _))| changes.contains_key(origin))
        .map(|(si, _)| si.clone())
        .collect();
    if replaced.is_empty() {
        return Ok(source.to_string());
    }
    let mut out = String::new();
    let mut end = 0;
    let formula_re = Regex::new(r"(?s)<f\b[^>]*?(?:/>|>.*?</f>)")?;
    for m in regex.find_iter(source) {
        let node = parse(m.as_str())?;
        if let Some(f) = node.child("f") {
            if f.attr("t") == "shared" && replaced.contains(f.attr("si")) {
                let (origin, text) = &masters[f.attr("si")];
                let formula = translate(text, origin, node.attr("r"))?;
                let replacement = format!("<f>{}</f>", quick_xml::escape::partial_escape(&formula));
                out.push_str(&source[end..m.start()]);
                out.push_str(&formula_re.replace(m.as_str(), regex::NoExpand(&replacement)));
                end = m.end();
            }
        }
    }
    out.push_str(&source[end..]);
    Ok(out)
}
fn sparse(source: &str, changes: &Value) -> Result<String> {
    let changes = changes.as_object().ok_or("invalid cell changes")?;
    if changes.is_empty() {
        return Ok(source.into());
    }
    let source = expand_shared(source, changes)?;
    let typed = changes.values().any(Value::is_object);
    let mut result = String::new();
    let mut end = 0;
    let mut replaced = BTreeSet::new();
    let regex = cell_regex();
    for m in regex.find_iter(&source) {
        let cell = m.as_str();
        let reference = attr(cell, "r").ok_or("target cell lacks coordinate")?;
        if let Some(value) = changes.get(&reference) {
            if replaced.insert(reference.clone()) {
                result.push_str(&source[end..m.start()]);
                result.push_str(&numeric_xml(&reference, value, attr(cell, "s").as_deref())?);
                end = m.end();
            }
        }
    }
    result.push_str(&source[end..]);
    for (reference, value) in changes {
        if replaced.contains(reference) {
            continue;
        }
        let (row, col) = position(reference)?;
        let rows = row_regex();
        let existing = rows
            .find_iter(&result)
            .find(|m| attr(m.as_str(), "r").as_deref() == Some(&row.to_string()))
            .map(|m| m.range());
        if existing.is_none() && typed {
            if result.contains("<sheetData/>") {
                result = result.replacen("<sheetData/>", "<sheetData></sheetData>", 1);
            }
            let at = rows
                .find_iter(&result)
                .find(|m| {
                    attr(m.as_str(), "r")
                        .and_then(|r| r.parse::<u32>().ok())
                        .is_some_and(|r| r > row)
                })
                .map(|m| m.start())
                .or_else(|| result.find("</sheetData>"))
                .ok_or("工作表 XML 缺少 sheetData 结束标记。")?;
            result.insert_str(at, &format!("<row r=\"{}\"></row>", row));
        }
        let m = rows
            .find_iter(&result)
            .find(|m| attr(m.as_str(), "r").as_deref() == Some(&row.to_string()))
            .ok_or_else(|| format!("模板缺少目标行 {}，停止写入。", row))?;
        let raw = m.as_str();
        if raw.ends_with("/>") {
            if typed {
                let replacement = raw.trim_end_matches("/>").to_string()
                    + ">"
                    + &numeric_xml(reference, value, None)?
                    + "</row>";
                result.replace_range(m.range(), &replacement);
                continue;
            }
            return Err(format!("模板缺少目标行 {}，停止写入。", row).into());
        }
        let start = raw.find('>').unwrap() + 1;
        let stop = raw.rfind("</row>").unwrap();
        let mut insertion = stop;
        for c in regex.find_iter(&raw[start..stop]) {
            if let Some(r) = attr(c.as_str(), "r") {
                if position(&r)?.1 > col {
                    insertion = start + c.start();
                    break;
                }
            }
        }
        let text = format!(
            "{}{}{}",
            &raw[..insertion],
            numeric_xml(reference, value, None)?,
            &raw[insertion..]
        );
        result.replace_range(m.range(), &text);
    }
    // Cell removal equality pins all non-target bytes, formulas and dimensions.
    let omit = |text: &str| -> String {
        regex
            .replace_all(text, |caps: &regex::Captures| {
                if attr(&caps[0], "r").is_some_and(|r| changes.contains_key(&r)) {
                    String::new()
                } else {
                    caps[0].to_string()
                }
            })
            .into_owned()
    };
    if !typed && omit(&source) != omit(&result) {
        return Err("工作表非目标单元格或公式发生变化，停止写入。".into());
    }
    if typed {
        let dimension = Regex::new(r#"<dimension\s+ref="([^"]+)""#)?;
        if let Some(c) = dimension.captures(&result) {
            let m = c.get(1).unwrap();
            let (start, end) = m
                .as_str()
                .split_once(':')
                .unwrap_or((m.as_str(), m.as_str()));
            let (mut minr, mut minc) = position(start)?;
            let (mut maxr, mut maxc) = position(end)?;
            for reference in changes.keys() {
                let (r, c) = position(reference)?;
                minr = minr.min(r);
                minc = minc.min(c);
                maxr = maxr.max(r);
                maxc = maxc.max(c);
            }
            let reference = if minr == maxr && minc == maxc {
                format!("{}{}", column(minc), minr)
            } else {
                format!("{}{}:{}{}", column(minc), minr, column(maxc), maxr)
            };
            result.replace_range(m.range(), &reference);
        }
    }
    Ok(result)
}
fn recalculate(source: &str) -> Result<String> {
    static CALC_RE: OnceLock<Regex> = OnceLock::new();
    let regex = CALC_RE
        .get_or_init(|| Regex::new(r"(?s)<calcPr\b[^>]*?(?:/>|>.*?</calcPr>)").unwrap());
    if let Some(m) = regex.find(source) {
        let matched = m.as_str();
        let (mut open, suffix) = if matched.ends_with("/>") {
            (matched.trim_end_matches("/>").to_string(), "/>".to_string())
        } else if let Some(gt) = matched.find('>') {
            (matched[..gt].to_string(), matched[gt..].to_string())
        } else {
            (matched.to_string(), String::new())
        };
        for key in ["fullCalcOnLoad", "forceFullCalc", "calcOnSave"] {
            open = Regex::new(&format!(r#"\s{}="[^"]*""#, key))?
                .replace_all(&open, "")
                .into_owned();
            open.push_str(&format!(" {}=\"1\"", key));
        }
        Ok(format!(
            "{}{}{}{}",
            &source[..m.start()],
            open,
            suffix,
            &source[m.end()..]
        ))
    } else {
        Ok(source.replace(
            "</workbook>",
            "<calcPr fullCalcOnLoad=\"1\" forceFullCalc=\"1\" calcOnSave=\"1\"/></workbook>",
        ))
    }
}
fn append_rows(source: &str, groups: &Value) -> Result<String> {
    let mut result = source.to_string();
    let mut appended = String::new();
    let mut last = None;
    let row_re = row_regex();
    let mut template_rows: BTreeMap<u64, &str> = BTreeMap::new();
    for m in row_re.find_iter(source) {
        if let Some(r_str) = attr(m.as_str(), "r") {
            if let Ok(r_num) = r_str.parse::<u64>() {
                template_rows.insert(r_num, m.as_str());
            }
        }
    }
    for row in groups.as_array().ok_or("invalid appended rows")? {
        let from = row["source_row"].as_u64().ok_or("invalid source row")?;
        let to = row["target_row"].as_u64().ok_or("invalid target row")?;
        let template = *template_rows
            .get(&from)
            .ok_or_else(|| format!("工作表 XML 未找到模板第 {} 行。", from))?;
        let mut text = template.to_string();
        text = Regex::new(&format!(r#"(<row\b[^>]*\br="){}("[^>]*>)"#, from))?
            .replacen(&text, 1, format!("${{1}}{}${{2}}", to))
            .into_owned();
        text = Regex::new(&format!(r#"(<c\b[^>]*\br="[A-Z]+){}(\")"#, from))?
            .replace_all(&text, format!("${{1}}{}${{2}}", to))
            .into_owned();
        // Existing required template cells only; sparse insertion isn't allowed.
        for reference in row["changes"]
            .as_object()
            .ok_or("invalid appended changes")?
            .keys()
        {
            if !cell_regex()
                .find_iter(&text)
                .any(|m| attr(m.as_str(), "r").as_deref() == Some(reference))
            {
                return Err(format!("模板行缺少单元格 {}。", reference).into());
            }
        }
        appended.push_str(&sparse(&text, &row["changes"])?);
        last = Some(to);
    }
    if !source.contains("</sheetData>") {
        return Err("工作表 XML 缺少 sheetData 结束标记。".into());
    }
    result = result.replacen("</sheetData>", &format!("{}</sheetData>", appended), 1);
    if let Some(last) = last {
        let dimension = Regex::new(r#"<dimension\s+ref="([^"]+)""#)?;
        let c = dimension
            .captures(&result)
            .ok_or("工作表 XML 缺少 dimension。")?;
        let m = c.get(1).unwrap();
        let existing_last = Regex::new(r"(\d+)$")?
            .captures(m.as_str())
            .and_then(|caps| caps.get(1))
            .and_then(|d| d.as_str().parse::<u64>().ok())
            .unwrap_or(0);
        let replacement = Regex::new(r"\d+$")?
            .replace(m.as_str(), last.max(existing_last).to_string())
            .into_owned();
        result.replace_range(m.range(), &replacement);
    }
    Ok(result)
}
fn verify_package(payload: &Value) -> Result<Value> {
    let original = payload["original"].as_str().ok_or("missing original")?;
    let mut a = ZipArchive::new(File::open(original)?)?;
    let mut b = ZipArchive::new(File::open(
        payload["output"].as_str().ok_or("missing output")?,
    )?)?;
    let an: Vec<_> = a.file_names().map(str::to_string).collect();
    let bn: Vec<_> = b.file_names().map(str::to_string).collect();
    if an != bn {
        return Err(format!(
            "XLSX 包结构发生变化：{}",
            Path::new(original).file_name().unwrap().to_string_lossy()
        )
        .into());
    }
    for i in 0..a.len() {
        let mut aa = a.by_index(i)?;
        if payload["changed_parts"]
            .as_array()
            .is_some_and(|ps| ps.iter().any(|p| p == aa.name()))
        {
            continue;
        }
        let mut bb = b.by_index(i)?;
        let mut av = Vec::new();
        let mut bv = Vec::new();
        aa.read_to_end(&mut av)?;
        bb.read_to_end(&mut bv)?;
        if av != bv {
            return Err(format!("XLSX 非目标部件被改动：{} / {}", original, aa.name()).into());
        }
    }
    Ok(json!({"verified":true}))
}
fn patch_package(payload: &Value) -> Result<Value> {
    let original = payload["original"].as_str().ok_or("missing original")?;
    let output = payload["output"].as_str().ok_or("missing output")?;
    if Path::new(original).canonicalize()? == Path::new(output).canonicalize().unwrap_or_default() {
        return Err("不能覆盖输入工作簿".into());
    }
    let mut source = ZipArchive::new(File::open(original)?)?;
    let (sheet_paths, _) = paths(&mut source)?;
    let mut changes = BTreeMap::new();
    let mut append = BTreeMap::new();
    let resolve = |values: &Value| -> Result<BTreeMap<String, Value>> {
        let mut result = BTreeMap::new();
        for (name, value) in values.as_object().into_iter().flat_map(|m| m.iter()) {
            let part = sheet_paths
                .as_array()
                .unwrap()
                .iter()
                .find(|s| s["name"] == *name)
                .ok_or_else(|| format!("XLSX 包内未找到工作表：{}", name))?["path"]
                .as_str()
                .unwrap();
            result.insert(part.to_string(), value.clone());
        }
        Ok(result)
    };
    let spot_rows = resolve(&payload["spot_rows"])?;
    let dates = resolve(&payload["date_extensions"])?;
    let row_heights = resolve(&payload["row_heights"])?;
    let replacements = payload["replace_parts"]
        .as_object()
        .cloned()
        .unwrap_or_default();
    for name in replacements.keys() {
        if !source.file_names().any(|n| n == name) {
            return Err(format!("XLSX 部件缺失：{}", name).into());
        }
    }
    for (name, value) in payload["changes"]
        .as_object()
        .into_iter()
        .flat_map(|m| m.iter())
    {
        let path = sheet_paths
            .as_array()
            .unwrap()
            .iter()
            .find(|s| s["name"] == *name)
            .ok_or_else(|| format!("XLSX 包内未找到工作表：{}", name))?["path"]
            .as_str()
            .unwrap()
            .to_string();
        changes.insert(path, value.clone());
    }
    for (name, value) in payload["append"]
        .as_object()
        .into_iter()
        .flat_map(|m| m.iter())
    {
        let path = sheet_paths
            .as_array()
            .unwrap()
            .iter()
            .find(|s| s["name"] == *name)
            .ok_or_else(|| format!("XLSX 包内未找到工作表：{}", name))?["path"]
            .as_str()
            .unwrap()
            .to_string();
        append.insert(path, value.clone());
    }
    if changes.is_empty()
        && append.is_empty()
        && spot_rows.is_empty()
        && dates.is_empty()
        && row_heights.is_empty()
        && replacements.is_empty()
        && payload["recalculate"] != true
    {
        std::fs::copy(original, output)?;
        return Ok(json!({"changed_parts":[]}));
    }
    let mut writer = ZipWriter::new(File::create(output)?);
    writer.set_raw_comment(source.comment().to_vec().into_boxed_slice())?;
    let mut changed = Vec::new();
    for i in 0..source.len() {
        let mut member = source.by_index(i)?;
        let name = member.name().to_string();
        if changes.contains_key(&name)
            || append.contains_key(&name)
            || spot_rows.contains_key(&name)
            || dates.contains_key(&name)
            || row_heights.contains_key(&name)
            || replacements.contains_key(&name)
            || (name == "xl/workbook.xml" && payload["recalculate"] == true)
        {
            let mut text = String::new();
            member.read_to_string(&mut text)?;
            if let Some(replacement) = replacements.get(&name) {
                text = replacement
                    .as_str()
                    .ok_or("replacement part must be XML text")?
                    .to_string();
            }
            if let Some(values) = dates.get(&name) {
                text = patch::extend_dates(&text, values)?;
            }
            if let Some(values) = spot_rows.get(&name) {
                text = patch::spot_rows(&text, values)?;
            }
            if let Some(rows) = append.get(&name) {
                text = append_rows(&text, rows)?;
            }
            if let Some(values) = changes.get(&name) {
                text = sparse(&text, values)?;
            }
            if let Some(heights) = row_heights.get(&name) {
                text = patch::row_heights(&text, heights)?;
            }
            if name == "xl/workbook.xml" && payload["recalculate"] == true {
                text = recalculate(&text)?;
            }
            let options = SimpleFileOptions::default()
                .compression_method(member.compression())
                .last_modified_time(member.last_modified().unwrap_or_default())
                .unix_permissions(member.unix_mode().unwrap_or(0o600));
            writer.start_file(&name, options)?;
            writer.write_all(text.as_bytes())?;
            changed.push(json!(name));
        } else {
            writer.raw_copy_file(member)?;
        }
    }
    writer.finish()?;
    verify_package(&json!({"original":original,"output":output,"changed_parts":changed}))?;
    Ok(json!({"changed_parts":changed}))
}
fn decode_xml_text(buf: &mut String, event: &Event<'_>, reader: &Reader<impl std::io::BufRead>) -> Result<()> {
    match event {
        Event::Text(t) => {
            buf.push_str(&t.xml_content(quick_xml::XmlVersion::Implicit1_0)?);
        }
        Event::CData(t) => {
            buf.push_str(&t.xml_content(quick_xml::XmlVersion::Implicit1_0)?);
        }
        Event::GeneralRef(t) => {
            let name = t.decode()?;
            let escaped = format!("&{};", name);
            buf.push_str(&quick_xml::escape::unescape(&escaped)?);
        }
        _ => {}
    }
    let _ = reader;
    Ok(())
}

fn stream_shared_strings(zip: &mut ZipArchive<File>) -> Result<Vec<String>> {
    let Ok(member) = zip.by_name("xl/sharedStrings.xml") else {
        return Ok(Vec::new());
    };
    let mut reader = Reader::from_reader(BufReader::new(member));
    let mut buf = Vec::with_capacity(4096);
    let mut out = Vec::new();
    let mut in_si = false;
    let mut in_rph = false;
    let mut in_t = false;
    let mut current = String::new();
    loop {
        buf.clear();
        match reader.read_event_into(&mut buf)? {
            Event::Start(ref e) => match e.local_name().as_ref() {
                b"si" => {
                    in_si = true;
                    current.clear();
                }
                b"rPh" if in_si => in_rph = true,
                b"t" if in_si && !in_rph => in_t = true,
                _ => {}
            },
            Event::Empty(ref e) => {
                if e.local_name().as_ref() == b"si" {
                    out.push(String::new());
                }
            }
            Event::End(ref e) => match e.local_name().as_ref() {
                b"si" => {
                    in_si = false;
                    in_rph = false;
                    in_t = false;
                    out.push(std::mem::take(&mut current));
                }
                b"rPh" => in_rph = false,
                b"t" => in_t = false,
                _ => {}
            },
            ev @ (Event::Text(_) | Event::CData(_) | Event::GeneralRef(_)) if in_t => {
                decode_xml_text(&mut current, &ev, &reader)?;
            }
            Event::Eof => break,
            _ => {}
        }
    }
    Ok(out)
}

fn stream_style_formats(zip: &mut ZipArchive<File>) -> Result<(Vec<u32>, BTreeMap<String, String>)> {
    let mut format_ids = Vec::new();
    let mut custom_formats = BTreeMap::new();
    let Ok(member) = zip.by_name("xl/styles.xml") else {
        return Ok((vec![0], custom_formats));
    };
    let mut reader = Reader::from_reader(BufReader::new(member));
    let mut buf = Vec::with_capacity(4096);
    let mut in_cell_xfs = false;
    loop {
        buf.clear();
        let ev = reader.read_event_into(&mut buf)?;
        match ev {
            Event::Start(ref e) | Event::Empty(ref e) => {
                let is_start = matches!(ev, Event::Start(_));
                match e.local_name().as_ref() {
                    b"numFmt" => {
                        let (mut id, mut code) = (None, None);
                        for a in e.attributes() {
                            let a = a?;
                            match a.key.as_ref() {
                                b"numFmtId" => {
                                    id = Some(
                                        a.decoded_and_normalized_value(
                                            quick_xml::XmlVersion::Implicit1_0,
                                            reader.decoder(),
                                        )?
                                        .into_owned(),
                                    );
                                }
                                b"formatCode" => {
                                    code = Some(
                                        a.decoded_and_normalized_value(
                                            quick_xml::XmlVersion::Implicit1_0,
                                            reader.decoder(),
                                        )?
                                        .into_owned(),
                                    );
                                }
                                _ => {}
                            }
                        }
                        if let (Some(id), Some(code)) = (id, code) {
                            custom_formats.insert(id, code);
                        }
                    }
                    b"cellXfs" if is_start => in_cell_xfs = true,
                    b"xf" if in_cell_xfs => {
                        let mut fid = 0u32;
                        for a in e.attributes() {
                            let a = a?;
                            if a.key.as_ref() == b"numFmtId" {
                                fid = a
                                    .decoded_and_normalized_value(
                                        quick_xml::XmlVersion::Implicit1_0,
                                        reader.decoder(),
                                    )?
                                    .parse::<u32>()?;
                            }
                        }
                        format_ids.push(fid);
                    }
                    _ => {}
                }
            }
            Event::End(ref e) => {
                if e.local_name().as_ref() == b"cellXfs" {
                    in_cell_xfs = false;
                }
            }
            Event::Eof => break,
            _ => {}
        }
    }
    if format_ids.is_empty() {
        format_ids.push(0);
    }
    Ok((format_ids, custom_formats))
}

fn scalar_from_xml(kind: &str, raw: &str, inline: &str, strings: &[String]) -> Result<Value> {
    Ok(match kind {
        "s" => {
            if raw.is_empty() {
                Value::Null
            } else {
                let idx = raw.parse::<usize>()?;
                json!(strings.get(idx).ok_or("shared string out of range")?)
            }
        }
        "b" => {
            if raw.is_empty() {
                Value::Null
            } else {
                json!(raw.parse::<i32>()? != 0)
            }
        }
        "inlineStr" => json!(inline),
        "str" | "e" | "d" => {
            if raw.is_empty() {
                Value::Null
            } else {
                json!(raw)
            }
        }
        _ => {
            if raw.is_empty() {
                Value::Null
            } else if !raw.contains(['.', 'e', 'E']) {
                match raw.parse::<i64>() {
                    Ok(value) => json!(value),
                    Err(_) => {
                        if !Regex::new(r"^[+-]?[0-9]+$")?.is_match(raw) {
                            return Err("invalid integer cell value".into());
                        }
                        json!({"number_text": raw, "integer": true})
                    }
                }
            } else {
                let value = raw.parse::<f64>()?;
                if value.is_finite() {
                    json!(value)
                } else {
                    json!({"number_text": raw, "integer": false})
                }
            }
        }
    })
}

fn read_snapshots(payload: &Value) -> Result<Value> {
    let path = payload["path"].as_str().ok_or("missing path")?;
    let requested = payload["sheets"]
        .as_object()
        .ok_or("missing sheets map")?;
    let data_only = payload["data_only"].as_bool().unwrap_or(false);
    let max_col = payload["max_col"].as_u64().and_then(|v| u32::try_from(v).ok());
    let mut zip = ZipArchive::new(File::open(path)?)?;
    let (descriptors, epoch1904) = paths(&mut zip)?;
    let (format_ids, custom_formats) = stream_style_formats(&mut zip)?;
    let strings = stream_shared_strings(&mut zip)?;
    let mut part_by_name: BTreeMap<String, String> = BTreeMap::new();
    let mut sheetnames: Vec<Value> = Vec::new();
    for descriptor in descriptors.as_array().unwrap() {
        if let (Some(n), Some(p)) = (descriptor["name"].as_str(), descriptor["path"].as_str()) {
            part_by_name.insert(n.to_string(), p.to_string());
            sheetnames.push(json!(n));
        }
    }
    let mut out_sheets = serde_json::Map::new();
    for (sheet_name, rows_val) in requested {
        let part = part_by_name
            .get(sheet_name)
            .ok_or_else(|| format!("工作表不存在：{}", sheet_name))?;
        let target_rows: HashSet<u32> = rows_val
            .as_array()
            .ok_or("sheet rows must be an array")?
            .iter()
            .filter_map(Value::as_u64)
            .filter_map(|v| u32::try_from(v).ok())
            .collect();
        let max_target_row = target_rows.iter().copied().max().unwrap_or(0);
        let mut sheet_rows: serde_json::Map<String, Value> = serde_json::Map::new();
        if max_target_row > 0 {
            let member = zip.by_name(part).map_err(|_| "工作表部件缺失")?;
            let mut reader = Reader::from_reader(BufReader::with_capacity(65536, member));
            let mut buf = Vec::with_capacity(4096);
            let mut row_counter: u32 = 0;
            let mut in_target_row = false;
            let mut col_counter: u32 = 0;
            let mut in_cell = false;
            let mut cell_col: u32 = 0;
            let mut cell_kind = String::new();
            let mut cell_style: u32 = 0;
            let mut in_v = false;
            let mut in_f = false;
            let mut has_f = false;
            let mut f_type = String::new();
            let mut f_si = String::new();
            let mut f_shared_empty = false;
            let mut shared_formulas: BTreeMap<String, (String, String)> = BTreeMap::new();
            let mut in_is = false;
            let mut in_rph = false;
            let mut in_t = false;
            let mut v_text = String::new();
            let mut f_text = String::new();
            let mut is_text = String::new();
            let mut current_row_cells: Vec<Value> = Vec::new();
            loop {
                buf.clear();
                match reader.read_event_into(&mut buf)? {
                    Event::Start(ref e) => match e.local_name().as_ref() {
                        b"row" => {
                            let mut parsed_r = None;
                            for a in e.attributes() {
                                let a = a?;
                                if a.key.as_ref() == b"r" {
                                    parsed_r = Some(std::str::from_utf8(&a.value)?.parse::<u32>()?);
                                    break;
                                }
                            }
                            row_counter = parsed_r.unwrap_or(row_counter + 1);
                            if row_counter > max_target_row {
                                break;
                            }
                            col_counter = 0;
                            in_target_row = target_rows.contains(&row_counter);
                            if in_target_row {
                                current_row_cells.clear();
                            }
                        }
                        b"c" if in_target_row || !data_only => {
                            let mut parsed_col = None;
                            let mut style = 0u32;
                            cell_kind.clear();
                            for a in e.attributes() {
                                let a = a?;
                                match a.key.as_ref() {
                                    b"r" => {
                                        let (_, c) = position(std::str::from_utf8(&a.value)?)?;
                                        parsed_col = Some(c);
                                    }
                                    b"t" => {
                                        cell_kind.push_str(std::str::from_utf8(&a.value)?);
                                    }
                                    b"s" => {
                                        style = std::str::from_utf8(&a.value)?.parse::<u32>()?;
                                    }
                                    _ => {}
                                }
                            }
                            let c = parsed_col.unwrap_or(col_counter + 1);
                            col_counter = c;
                            if in_target_row && max_col.is_some_and(|mc| c > mc) {
                                in_cell = false;
                                continue;
                            }
                            in_cell = true;
                            cell_col = c;
                            cell_style = style;
                            v_text.clear();
                            f_text.clear();
                            is_text.clear();
                            has_f = false;
                            f_type.clear();
                            f_si.clear();
                            f_shared_empty = false;
                        }
                        b"v" if in_cell && in_target_row => in_v = true,
                        b"f" if in_cell && !data_only => {
                            in_f = true;
                            has_f = true;
                            f_type.clear();
                            f_si.clear();
                            for a in e.attributes() {
                                let a = a?;
                                match a.key.as_ref() {
                                    b"t" => {
                                        f_type = std::str::from_utf8(&a.value)?.to_string();
                                        if matches!(a.value.as_ref(), b"array" | b"dataTable") {
                                            f_shared_empty = true;
                                        }
                                    }
                                    b"si" => {
                                        f_si = std::str::from_utf8(&a.value)?.to_string();
                                    }
                                    _ => {}
                                }
                            }
                        }
                        b"is" if in_cell && in_target_row => in_is = true,
                        b"rPh" if in_is => in_rph = true,
                        b"t" if in_is && !in_rph => in_t = true,
                        _ => {}
                    },
                    Event::Empty(ref e) => match e.local_name().as_ref() {
                        b"row" => {
                            let mut parsed_r = None;
                            for a in e.attributes() {
                                let a = a?;
                                if a.key.as_ref() == b"r" {
                                    parsed_r = Some(std::str::from_utf8(&a.value)?.parse::<u32>()?);
                                    break;
                                }
                            }
                            row_counter = parsed_r.unwrap_or(row_counter + 1);
                            if row_counter > max_target_row {
                                break;
                            }
                        }
                        b"c" if in_target_row => {
                            let mut parsed_col = None;
                            let mut style = 0u32;
                            let mut kind = String::new();
                            for a in e.attributes() {
                                let a = a?;
                                match a.key.as_ref() {
                                    b"r" => {
                                        let (_, c) = position(std::str::from_utf8(&a.value)?)?;
                                        parsed_col = Some(c);
                                    }
                                    b"s" => {
                                        style = std::str::from_utf8(&a.value)?.parse::<u32>()?;
                                    }
                                    b"t" => {
                                        kind.push_str(std::str::from_utf8(&a.value)?);
                                    }
                                    _ => {}
                                }
                            }
                            let c = parsed_col.unwrap_or(col_counter + 1);
                            col_counter = c;
                            if max_col.is_some_and(|mc| c > mc) {
                                continue;
                            }
                            current_row_cells.push(json!([c, Value::Null, kind, style]));
                        }
                        b"f" if in_cell && !data_only => {
                            has_f = true;
                            f_type.clear();
                            f_si.clear();
                            for a in e.attributes() {
                                let a = a?;
                                match a.key.as_ref() {
                                    b"t" => {
                                        f_type = std::str::from_utf8(&a.value)?.to_string();
                                    }
                                    b"si" => {
                                        f_si = std::str::from_utf8(&a.value)?.to_string();
                                    }
                                    _ => {}
                                }
                            }
                            if f_type != "shared" {
                                f_shared_empty = true;
                            }
                        }
                        _ => {}
                    },
                    Event::End(ref e) => match e.local_name().as_ref() {
                        b"row" if in_target_row => {
                            in_target_row = false;
                            sheet_rows.insert(
                                row_counter.to_string(),
                                Value::Array(std::mem::take(&mut current_row_cells)),
                            );
                        }
                        b"c" if in_cell => {
                            in_cell = false;
                            in_v = false;
                            in_f = false;
                            in_is = false;
                            in_rph = false;
                            in_t = false;
                            if !data_only && has_f && f_type == "shared" && !f_text.is_empty() {
                                let coord = format!("{}{}", column(cell_col), row_counter);
                                shared_formulas.insert(f_si.clone(), (coord, f_text.clone()));
                            }
                            if !in_target_row {
                                continue;
                            }
                            if !data_only && has_f {
                                if f_shared_empty {
                                    current_row_cells.push(json!([
                                        cell_col,
                                        Value::Null,
                                        "f_complex",
                                        cell_style
                                    ]));
                                } else if f_type == "shared" {
                                    if !f_text.is_empty() {
                                        current_row_cells.push(json!([
                                            cell_col,
                                            format!("={f_text}"),
                                            "f",
                                            cell_style
                                        ]));
                                    } else if let Some((origin, text)) = shared_formulas.get(&f_si)
                                    {
                                        let coord = format!("{}{}", column(cell_col), row_counter);
                                        let translated = translate(text, origin, &coord)?;
                                        current_row_cells.push(json!([
                                            cell_col,
                                            format!("={translated}"),
                                            "f",
                                            cell_style
                                        ]));
                                    } else {
                                        current_row_cells.push(json!([
                                            cell_col,
                                            Value::Null,
                                            "f_complex",
                                            cell_style
                                        ]));
                                    }
                                } else {
                                    current_row_cells.push(json!([
                                        cell_col,
                                        format!("={f_text}"),
                                        "f",
                                        cell_style
                                    ]));
                                }
                            } else {
                                let val = scalar_from_xml(&cell_kind, &v_text, &is_text, &strings)?;
                                current_row_cells.push(json!([
                                    cell_col,
                                    val,
                                    cell_kind,
                                    cell_style
                                ]));
                            }
                        }
                        b"v" => in_v = false,
                        b"f" => in_f = false,
                        b"is" => {
                            in_is = false;
                            in_rph = false;
                            in_t = false;
                        }
                        b"rPh" => in_rph = false,
                        b"t" => in_t = false,
                        _ => {}
                    },
                    ev @ (Event::Text(_) | Event::CData(_) | Event::GeneralRef(_)) if in_cell => {
                        if in_v {
                            decode_xml_text(&mut v_text, &ev, &reader)?;
                        } else if in_f {
                            decode_xml_text(&mut f_text, &ev, &reader)?;
                        } else if in_t {
                            decode_xml_text(&mut is_text, &ev, &reader)?;
                        }
                    }
                    Event::Eof => break,
                    _ => {}
                }
            }
        }
        out_sheets.insert(sheet_name.clone(), Value::Object(sheet_rows));
    }
    Ok(json!({
        "epoch1904": epoch1904,
        "sheetnames": sheetnames,
        "format_ids": format_ids,
        "custom_formats": custom_formats,
        "sheets": out_sheets,
    }))
}

fn scan_spot(payload: &Value) -> Result<Value> {
    let path = payload["path"].as_str().ok_or("missing path")?;
    let wanted: Vec<&str> = payload["sheets"]
        .as_array()
        .ok_or("missing sheets array")?
        .iter()
        .filter_map(Value::as_str)
        .collect();
    let mut zip = ZipArchive::new(File::open(path)?)?;
    let (descriptors, epoch1904) = paths(&mut zip)?;
    let (format_ids, custom_formats) = stream_style_formats(&mut zip)?;
    let strings = stream_shared_strings(&mut zip)?;
    let mut part_by_name: BTreeMap<String, String> = BTreeMap::new();
    let mut sheetnames: Vec<Value> = Vec::new();
    for descriptor in descriptors.as_array().unwrap() {
        if let (Some(n), Some(p)) = (descriptor["name"].as_str(), descriptor["path"].as_str()) {
            part_by_name.insert(n.to_string(), p.to_string());
            sheetnames.push(json!(n));
        }
    }
    let mut out_sheets = serde_json::Map::new();
    for sheet_name in wanted {
        let Some(part) = part_by_name.get(sheet_name) else {
            continue;
        };
        let member = zip.by_name(part).map_err(|_| "工作表部件缺失")?;
        let mut reader = Reader::from_reader(BufReader::with_capacity(65536, member));
        let mut buf = Vec::with_capacity(4096);
        let mut shared: BTreeMap<String, (String, String)> = BTreeMap::new();
        let mut max_row: u32 = 0;
        let mut row_counter: u32 = 0;
        let mut col_counter: u32 = 0;
        let mut in_sheet_data = false;
        let mut in_row = false;
        let mut in_cell = false;
        let mut cell_col: u32 = 0;
        let mut cell_style: u32 = 0;
        let mut cell_kind = String::new();
        let mut in_v = false;
        let mut in_f = false;
        let mut has_f = false;
        let mut f_type = String::new();
        let mut f_si = String::new();
        let mut in_is = false;
        let mut in_rph = false;
        let mut in_t = false;
        let mut v_text = String::new();
        let mut f_text = String::new();
        let mut is_text = String::new();

        // Inherited style indices (-1 = "General", updated whenever style_id != 0, matching ReadOnlyCell.has_style).
        let mut inherited_a: i64 = -1;
        let mut inherited_b_y: [i64; 24] = [-1; 24];
        let mut prev_emitted_b_y: Option<[i64; 24]> = None;

        // Per-row scratch buffers
        let mut row_a_val = Value::Null;
        let mut row_a_kind = String::new();
        let mut row_a_style: u32 = 0;
        let mut row_b_y: Vec<Value> = vec![Value::Null; 24];
        let mut row_has_content = false;
        let mut emitted_rows: Vec<Value> = Vec::new();

        loop {
            buf.clear();
            let ev = reader.read_event_into(&mut buf)?;
            match ev {
                Event::Start(ref e) | Event::Empty(ref e) => {
                    let is_empty = matches!(ev, Event::Empty(_));
                    match e.local_name().as_ref() {
                        b"dimension" => {
                            for a in e.attributes() {
                                let a = a?;
                                if a.key.as_ref() == b"ref" {
                                    let r = std::str::from_utf8(&a.value)?;
                                    let end_part = r.rsplit(':').next().unwrap_or(r);
                                    if let Ok((dr, _)) = position(end_part) {
                                        max_row = max_row.max(dr);
                                    }
                                    break;
                                }
                            }
                        }
                        b"sheetData" => in_sheet_data = !is_empty,
                        b"row" if in_sheet_data => {
                            let mut parsed_r = None;
                            for a in e.attributes() {
                                let a = a?;
                                if a.key.as_ref() == b"r" {
                                    parsed_r = Some(std::str::from_utf8(&a.value)?.parse::<u32>()?);
                                    break;
                                }
                            }
                            row_counter = parsed_r.unwrap_or(row_counter + 1);
                            max_row = max_row.max(row_counter);
                            col_counter = 0;
                            if !is_empty && row_counter >= 2 {
                                in_row = true;
                                row_a_val = Value::Null;
                                row_a_kind.clear();
                                row_a_style = 0;
                                for slot in &mut row_b_y {
                                    *slot = Value::Null;
                                }
                                row_has_content = false;
                            }
                        }
                        b"c" if in_sheet_data => {
                            let mut parsed_pos = None;
                            let mut style = 0u32;
                            cell_kind.clear();
                            for a in e.attributes() {
                                let a = a?;
                                match a.key.as_ref() {
                                    b"r" => {
                                        parsed_pos = Some(position(std::str::from_utf8(&a.value)?)?);
                                    }
                                    b"t" => {
                                        cell_kind.push_str(std::str::from_utf8(&a.value)?);
                                    }
                                    b"s" => {
                                        style = std::str::from_utf8(&a.value)?.parse::<u32>()?;
                                    }
                                    _ => {}
                                }
                            }
                            let (r, c) = parsed_pos.unwrap_or((row_counter, col_counter + 1));
                            col_counter = c;
                            max_row = max_row.max(r);
                            if in_row {
                                if c == 1 && style != 0 {
                                    inherited_a = style as i64;
                                } else if (2..=25).contains(&c) && style != 0 {
                                    inherited_b_y[(c - 2) as usize] = style as i64;
                                }
                            }
                            if !is_empty {
                                in_cell = true;
                                cell_col = c;
                                cell_style = style;
                                has_f = false;
                                f_type.clear();
                                f_si.clear();
                                v_text.clear();
                                f_text.clear();
                                is_text.clear();
                            }
                        }
                        b"v" if in_cell && !is_empty => in_v = true,
                        b"f" if in_cell => {
                            has_f = true;
                            f_type.clear();
                            f_si.clear();
                            for a in e.attributes() {
                                let a = a?;
                                match a.key.as_ref() {
                                    b"t" => {
                                        f_type = std::str::from_utf8(&a.value)?.to_string();
                                    }
                                    b"si" => {
                                        f_si = std::str::from_utf8(&a.value)?.to_string();
                                    }
                                    _ => {}
                                }
                            }
                            if !is_empty {
                                in_f = true;
                            }
                        }
                        b"is" if in_cell && !is_empty => in_is = true,
                        b"rPh" if in_is && !is_empty => in_rph = true,
                        b"t" if in_is && !in_rph && !is_empty => in_t = true,
                        _ => {}
                    }
                }
                Event::End(ref e) => match e.local_name().as_ref() {
                    b"sheetData" => in_sheet_data = false,
                    b"row" if in_row => {
                        in_row = false;
                        let fmts_json = if prev_emitted_b_y.as_ref() == Some(&inherited_b_y) {
                            Value::Null
                        } else {
                            prev_emitted_b_y = Some(inherited_b_y);
                            json!(inherited_b_y.as_slice())
                        };
                        emitted_rows.push(json!([
                            row_counter,
                            row_a_val,
                            row_a_kind,
                            row_a_style,
                            row_has_content,
                            inherited_a,
                            row_b_y,
                            fmts_json,
                        ]));
                        row_a_val = Value::Null;
                        row_a_kind = String::new();
                        row_b_y = vec![Value::Null; 24];
                    }
                    b"c" if in_cell => {
                        in_cell = false;
                        in_v = false;
                        in_f = false;
                        in_is = false;
                        in_rph = false;
                        in_t = false;
                        if has_f && f_type == "shared" && !f_text.is_empty() {
                            let coord = format!("{}{}", column(cell_col), row_counter);
                            shared.insert(f_si.clone(), (coord, f_text.clone()));
                        }
                        if in_row {
                            let val = if has_f {
                                if f_type == "shared" {
                                    if !f_text.is_empty() {
                                        json!(format!("={}", f_text))
                                    } else if let Some((origin, text)) = shared.get(&f_si) {
                                        let coord = format!("{}{}", column(cell_col), row_counter);
                                        json!(format!("={}", translate(text, origin, &coord)?))
                                    } else {
                                        json!("=")
                                    }
                                } else {
                                    json!(format!("={}", f_text))
                                }
                            } else {
                                scalar_from_xml(&cell_kind, &v_text, &is_text, &strings)?
                            };
                            let non_empty = !val.is_null() && val.as_str() != Some("");
                            if non_empty {
                                row_has_content = true;
                            }
                            if cell_col == 1 {
                                row_a_val = val;
                                row_a_kind = if has_f {
                                    "f".to_string()
                                } else {
                                    cell_kind.clone()
                                };
                                row_a_style = cell_style;
                            } else if (2..=25).contains(&cell_col) {
                                row_b_y[(cell_col - 2) as usize] = val;
                            }
                        }
                    }
                    b"v" => in_v = false,
                    b"f" => in_f = false,
                    b"is" => {
                        in_is = false;
                        in_rph = false;
                        in_t = false;
                    }
                    b"rPh" => in_rph = false,
                    b"t" => in_t = false,
                    _ => {}
                },
                ev @ (Event::Text(_) | Event::CData(_) | Event::GeneralRef(_)) if in_cell => {
                    if in_v {
                        decode_xml_text(&mut v_text, &ev, &reader)?;
                    } else if in_f {
                        decode_xml_text(&mut f_text, &ev, &reader)?;
                    } else if in_t {
                        decode_xml_text(&mut is_text, &ev, &reader)?;
                    }
                }
                Event::Eof => break,
                _ => {}
            }
        }
        out_sheets.insert(
            sheet_name.to_string(),
            json!({
                "max_row": max_row,
                "rows": emitted_rows,
                "final_a_style": inherited_a,
                "final_styles": inherited_b_y.as_slice(),
            }),
        );
    }
    Ok(json!({
        "epoch1904": epoch1904,
        "sheetnames": sheetnames,
        "format_ids": format_ids,
        "custom_formats": custom_formats,
        "sheets": out_sheets,
    }))
}

fn scan_transaction(payload: &Value) -> Result<Value> {
    let path = payload["path"].as_str().ok_or("missing path")?;
    let sheet_name = payload["sheet"].as_str().ok_or("missing sheet")?;
    let mut zip = ZipArchive::new(File::open(path)?)?;
    let (descriptors, epoch1904) = paths(&mut zip)?;
    let (format_ids, custom_formats) = stream_style_formats(&mut zip)?;
    let strings = stream_shared_strings(&mut zip)?;
    let mut target_part: Option<String> = None;
    for descriptor in descriptors.as_array().unwrap() {
        if descriptor["name"].as_str() == Some(sheet_name) {
            target_part = descriptor["path"].as_str().map(str::to_string);
            break;
        }
    }
    let Some(part) = target_part else {
        return Ok(json!({"sheet_missing": true}));
    };
    let member = zip.by_name(&part).map_err(|_| "工作表部件缺失")?;
    let mut reader = Reader::from_reader(BufReader::with_capacity(65536, member));
    let mut buf = Vec::with_capacity(4096);
    let mut shared: BTreeMap<String, (String, String)> = BTreeMap::new();
    let mut row_counter: u32 = 0;
    let mut col_counter: u32 = 0;
    let mut in_sheet_data = false;
    let mut in_row = false;
    let mut in_cell = false;
    let mut cell_col: u32 = 0;
    let mut cell_style: u32 = 0;
    let mut cell_kind = String::new();
    let mut in_v = false;
    let mut in_f = false;
    let mut has_f = false;
    let mut f_type = String::new();
    let mut f_si = String::new();
    let mut in_is = false;
    let mut in_rph = false;
    let mut in_t = false;
    let mut v_text = String::new();
    let mut f_text = String::new();
    let mut is_text = String::new();
    let mut row_cells: Vec<Value> = Vec::new();
    let mut rows_out: Vec<Value> = Vec::new();

    loop {
        buf.clear();
        let ev = reader.read_event_into(&mut buf)?;
        match ev {
            Event::Start(ref e) | Event::Empty(ref e) => {
                let is_empty = matches!(ev, Event::Empty(_));
                match e.local_name().as_ref() {
                    b"sheetData" => in_sheet_data = !is_empty,
                    b"row" if in_sheet_data => {
                        let mut parsed_r = None;
                        for a in e.attributes() {
                            let a = a?;
                            if a.key.as_ref() == b"r" {
                                parsed_r = Some(std::str::from_utf8(&a.value)?.parse::<u32>()?);
                                break;
                            }
                        }
                        row_counter = parsed_r.unwrap_or(row_counter + 1);
                        col_counter = 0;
                        if !is_empty {
                            in_row = true;
                            row_cells.clear();
                        }
                    }
                    b"c" if in_sheet_data => {
                        let mut parsed_pos = None;
                        let mut style = 0u32;
                        cell_kind.clear();
                        for a in e.attributes() {
                            let a = a?;
                            match a.key.as_ref() {
                                b"r" => {
                                    parsed_pos = Some(position(std::str::from_utf8(&a.value)?)?);
                                }
                                b"t" => {
                                    cell_kind.push_str(std::str::from_utf8(&a.value)?);
                                }
                                b"s" => {
                                    style = std::str::from_utf8(&a.value)?.parse::<u32>()?;
                                }
                                _ => {}
                            }
                        }
                        let (_, c) = parsed_pos.unwrap_or((row_counter, col_counter + 1));
                        col_counter = c;
                        if is_empty {
                            if in_row && (3..=15).contains(&c) {
                                row_cells.push(json!([c, Value::Null, cell_kind, style]));
                            }
                        } else {
                            in_cell = true;
                            cell_col = c;
                            cell_style = style;
                            has_f = false;
                            f_type.clear();
                            f_si.clear();
                            v_text.clear();
                            f_text.clear();
                            is_text.clear();
                        }
                    }
                    b"v" if in_cell && !is_empty => in_v = true,
                    b"f" if in_cell => {
                        has_f = true;
                        f_type.clear();
                        f_si.clear();
                        for a in e.attributes() {
                            let a = a?;
                            match a.key.as_ref() {
                                b"t" => {
                                    f_type = std::str::from_utf8(&a.value)?.to_string();
                                }
                                b"si" => {
                                    f_si = std::str::from_utf8(&a.value)?.to_string();
                                }
                                _ => {}
                            }
                        }
                        if !is_empty {
                            in_f = true;
                        }
                    }
                    b"is" if in_cell && !is_empty => in_is = true,
                    b"rPh" if in_is && !is_empty => in_rph = true,
                    b"t" if in_is && !in_rph && !is_empty => in_t = true,
                    _ => {}
                }
            }
            Event::End(ref e) => match e.local_name().as_ref() {
                b"sheetData" => in_sheet_data = false,
                b"row" if in_row => {
                    in_row = false;
                    if !row_cells.is_empty() {
                        rows_out.push(json!([row_counter, std::mem::take(&mut row_cells)]));
                    }
                }
                b"c" if in_cell => {
                    in_cell = false;
                    in_v = false;
                    in_f = false;
                    in_is = false;
                    in_rph = false;
                    in_t = false;
                    if has_f && f_type == "shared" && !f_text.is_empty() {
                        let coord = format!("{}{}", column(cell_col), row_counter);
                        shared.insert(f_si.clone(), (coord, f_text.clone()));
                    }
                    if in_row && (3..=15).contains(&cell_col) {
                        let cached = scalar_from_xml(&cell_kind, &v_text, &is_text, &strings)?;
                        if has_f {
                            if matches!(f_type.as_str(), "array" | "dataTable") {
                                row_cells.push(json!([
                                    cell_col,
                                    Value::Null,
                                    "f_complex",
                                    cell_style,
                                    cached,
                                    cell_kind,
                                ]));
                            } else {
                                let fval = if f_type == "shared" {
                                    if !f_text.is_empty() {
                                        format!("={}", f_text)
                                    } else if let Some((origin, text)) = shared.get(&f_si) {
                                        let coord = format!("{}{}", column(cell_col), row_counter);
                                        format!("={}", translate(text, origin, &coord)?)
                                    } else {
                                        "=".to_string()
                                    }
                                } else {
                                    format!("={}", f_text)
                                };
                                row_cells.push(json!([
                                    cell_col,
                                    fval,
                                    "f",
                                    cell_style,
                                    cached,
                                    cell_kind,
                                ]));
                            }
                        } else {
                            row_cells.push(json!([cell_col, cached, cell_kind, cell_style]));
                        }
                    }
                }
                b"v" => in_v = false,
                b"f" => in_f = false,
                b"is" => {
                    in_is = false;
                    in_rph = false;
                    in_t = false;
                }
                b"rPh" => in_rph = false,
                b"t" => in_t = false,
                _ => {}
            },
            ev @ (Event::Text(_) | Event::CData(_) | Event::GeneralRef(_)) if in_cell => {
                if in_v {
                    decode_xml_text(&mut v_text, &ev, &reader)?;
                } else if in_f {
                    decode_xml_text(&mut f_text, &ev, &reader)?;
                } else if in_t {
                    decode_xml_text(&mut is_text, &ev, &reader)?;
                }
            }
            Event::Eof => break,
            _ => {}
        }
    }
    Ok(json!({
        "epoch1904": epoch1904,
        "format_ids": format_ids,
        "custom_formats": custom_formats,
        "rows": rows_out,
    }))
}

pub fn execute(payload: &Value) -> Result<Value> {
    match payload["action"].as_str().unwrap_or("") {
        "capabilities" => Ok(json!({"transaction":true,"inspection":true,"patch_package":true,"read_snapshots":true,"scan_spot":true,"scan_transaction":true,"row_heights":true})),
        "fingerprint" => {
            transaction::fingerprint(Path::new(payload["path"].as_str().ok_or("missing path")?))
        }
        "sheet_paths" => {
            let mut zip =
                ZipArchive::new(File::open(payload["path"].as_str().ok_or("missing path")?)?)?;
            let (paths, epoch) = paths(&mut zip)?;
            Ok(json!({"sheets":paths,"epoch1904":epoch}))
        }
        "inspect" => inspect(payload),
        "read_snapshots" => read_snapshots(payload),
        "scan_spot" => scan_spot(payload),
        "scan_transaction" => scan_transaction(payload),
        "patch_sparse_xml" => Ok(
            json!({"xml":sparse(payload["xml"].as_str().ok_or("missing xml")?,&payload["changes"])?}),
        ),
        "extend_dates_xml" => Ok(
            json!({"xml":patch::extend_dates(payload["xml"].as_str().ok_or("missing xml")?,&payload["dates"])?}),
        ),
        "patch_spot_rows" => Ok(
            json!({"xml":patch::spot_rows(payload["xml"].as_str().ok_or("missing xml")?,&payload["rows"])?}),
        ),
        "recalculate_xml" => {
            Ok(json!({"xml":recalculate(payload["xml"].as_str().ok_or("missing xml")?)?}))
        }
        "append_rows_xml" => Ok(
            json!({"xml":append_rows(payload["xml"].as_str().ok_or("missing xml")?,&payload["rows"])?}),
        ),
        "patch_package" => patch_package(payload),
        "verify_package" => verify_package(payload),
        other => Err(format!("unknown workbook action: {}", other).into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rust_xlsxwriter::{Format, Formula, Workbook};

    #[test]
    fn read_snapshots_streams_selected_rows_and_formats() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("snap.xlsx");
        let mut book = Workbook::new();
        let ws = book.add_worksheet();
        ws.set_name("整合数据").unwrap();
        let fmt = Format::new().set_num_format("0.00");
        ws.write_string(0, 0, "日期").unwrap();
        ws.write_string(0, 1, "电价").unwrap();
        for r in 1..=200 {
            ws.write_string(r, 0, format!("2026-01-{:02}", (r % 28) + 1)).unwrap();
            ws.write_number_with_format(r, 1, r as f64 * 1.5, &fmt).unwrap();
        }
        book.save(&file).unwrap();

        let res = read_snapshots(&json!({
            "path": file.to_string_lossy(),
            "sheets": { "整合数据": [1, 2, 201] }
        }))
        .unwrap();
        let rows = res["sheets"]["整合数据"].as_object().unwrap();
        assert_eq!(rows.len(), 3);
        assert_eq!(rows["1"][0][1], "日期");
        assert_eq!(rows["1"][1][1], "电价");
        assert_eq!(rows["2"][1][1], 1.5);
        assert_eq!(rows["201"][1][1], 300.0);
        let style_idx = rows["201"][1][3].as_u64().unwrap() as usize;
        let fid = res["format_ids"][style_idx].as_u64().unwrap();
        assert!(fid == 2 || res["custom_formats"][fid.to_string()] == "0.00");
    }

    #[test]
    fn scan_spot_and_scan_transaction_stream_correctly() {
        let dir = tempfile::tempdir().unwrap();
        let spot_file = dir.path().join("spot.xlsx");
        let mut book = Workbook::new();
        let ws = book.add_worksheet();
        ws.set_name("日前价格").unwrap();
        let date_fmt = Format::new().set_num_format("yyyy/mm/dd");
        let price_fmt = Format::new().set_num_format("0.0000");
        ws.write_string(0, 0, "日期").unwrap();
        ws.write_number_with_format(1, 0, 46300.0, &date_fmt).unwrap();
        for c in 1..=24u16 {
            ws.write_number_with_format(1, c, c as f64 * 10.0, &price_fmt).unwrap();
        }
        ws.write_string(2, 26, "tail-note").unwrap();
        book.save(&spot_file).unwrap();

        let res = scan_spot(&json!({
            "path": spot_file.to_string_lossy(),
            "sheets": ["日前价格", "实时价格"]
        }))
        .unwrap();
        let sheet = &res["sheets"]["日前价格"];
        assert_eq!(sheet["max_row"], 3);
        let rows = sheet["rows"].as_array().unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0][0], 2);
        assert_eq!(rows[0][1], 46300);
        assert_eq!(rows[0][4], true);
        assert_eq!(rows[0][6][0], 10);
        assert_eq!(rows[1][0], 3);
        assert_eq!(rows[1][4], true);

        let tx_file = dir.path().join("tx.xlsx");
        let mut tx = Workbook::new();
        let tws = tx.add_worksheet();
        tws.set_name("交易系统信息收集表").unwrap();
        tws.write_number_with_format(0, 2, 46300.0, &date_fmt).unwrap();
        tws.write_string(0, 3, "统调").unwrap();
        tws.write_formula(0, 4, Formula::new("=1+2").set_result("3")).unwrap();
        tws.write_number(0, 9, 46297.0).unwrap();
        tws.write_string(0, 10, "统调").unwrap();
        tx.save(&tx_file).unwrap();

        let tx_res = scan_transaction(&json!({
            "path": tx_file.to_string_lossy(),
            "sheet": "交易系统信息收集表"
        }))
        .unwrap();
        let tx_rows = tx_res["rows"].as_array().unwrap();
        assert_eq!(tx_rows.len(), 1);
        assert_eq!(tx_rows[0][0], 1);
        let cells = tx_rows[0][1].as_array().unwrap();
        let e_cell = cells.iter().find(|c| c[0] == 5).unwrap();
        assert_eq!(e_cell[1], "=1+2");
        assert_eq!(e_cell[2], "f");
        assert_eq!(e_cell[4], 3);

        let snap_data_only = read_snapshots(&json!({
            "path": tx_file.to_string_lossy(),
            "sheets": { "交易系统信息收集表": [1] },
            "data_only": true,
            "max_col": 15
        }))
        .unwrap();
        let snap_cells = snap_data_only["sheets"]["交易系统信息收集表"]["1"]
            .as_array()
            .unwrap();
        let snap_e = snap_cells.iter().find(|c| c[0] == 5).unwrap();
        assert_eq!(snap_e[1], 3);
    }
}
