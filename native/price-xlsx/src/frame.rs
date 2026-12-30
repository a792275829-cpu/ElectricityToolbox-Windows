//! Stream already-normalized table cells without constructing Python Cell objects.
use serde_json::{json, Value};
use std::fs::File;
use std::io::{BufRead, BufReader, BufWriter, Read, Write};
use zip::{write::SimpleFileOptions, CompressionMethod, ZipArchive, ZipWriter};
type Error = Box<dyn std::error::Error>;

fn column(mut n: usize) -> String {
    let mut result = Vec::new();
    while n > 0 {
        n -= 1;
        result.push(b'A' + (n % 26) as u8);
        n /= 26;
    }
    result.reverse();
    String::from_utf8(result).unwrap()
}

pub fn write(p: &Value) -> Result<Value, Error> {
    let path = p["path"].as_str().ok_or("missing skeleton")?;
    let rows = p["rows_path"].as_str().ok_or("missing rows path")?;
    let source = std::fs::read_to_string(path)?;
    let (head, tail) = source
        .split_once("<sheetData></sheetData>")
        .ok_or("unsupported table skeleton")?;
    let mut out = BufWriter::new(File::create(path)?);
    out.write_all(head.as_bytes())?;
    out.write_all(b"<sheetData>")?;
    let mut count = 0;
    for (index, line) in BufReader::new(File::open(rows)?).lines().enumerate() {
        let cells: Vec<Value> = serde_json::from_str(&line?)?;
        if index >= 1_048_576 || cells.len() > 16_384 {
            return Err("Excel table dimensions exceeded".into());
        }
        let row = index + 1;
        write!(out, "<row r=\"{row}\">")?;
        for (col, cell) in cells.iter().enumerate() {
            if cell.is_null() {
                continue;
            }
            let kind = cell[0].as_str().ok_or("missing cell type")?;
            let value = cell[1].as_str().ok_or("missing cell value")?;
            let style = cell[2].as_u64().ok_or("missing cell style")?;
            let coordinate = format!("{}{row}", column(col + 1));
            write!(out, "<c r=\"{coordinate}\" s=\"{style}\" t=\"{kind}\">")?;
            if !value.is_empty() {
                let text = quick_xml::escape::escape(value).replace('\r', "&#13;");
                match kind {
                    "inlineStr" => write!(out, "<is><t xml:space=\"preserve\">{text}</t></is>")?,
                    _ if cell.get(3).and_then(Value::as_bool).unwrap_or(false) => {
                        write!(out, "<f>{text}</f><v></v>")?
                    }
                    _ => write!(out, "<v>{text}</v>")?,
                }
            }
            out.write_all(b"</c>")?;
        }
        out.write_all(b"</row>")?;
        count += 1;
    }
    out.write_all(b"</sheetData>")?;
    out.write_all(tail.as_bytes())?;
    out.flush()?;
    Ok(json!({"protocol":1,"written":true,"rows":count}))
}

struct Cursor<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> Cursor<'a> {
    fn new(bytes: &'a [u8]) -> Self {
        Self { bytes, pos: 0 }
    }

    fn take(&mut self, len: usize) -> Result<&'a [u8], Error> {
        let end = self
            .pos
            .checked_add(len)
            .ok_or("binary frame length overflow")?;
        if end > self.bytes.len() {
            return Err("truncated binary frame payload".into());
        }
        let slice = &self.bytes[self.pos..end];
        self.pos = end;
        Ok(slice)
    }

    fn u8(&mut self) -> Result<u8, Error> {
        Ok(self.take(1)?[0])
    }

    fn u32(&mut self) -> Result<u32, Error> {
        Ok(u32::from_le_bytes(self.take(4)?.try_into().unwrap()))
    }

    fn i64(&mut self) -> Result<i64, Error> {
        Ok(i64::from_le_bytes(self.take(8)?.try_into().unwrap()))
    }

    fn f64(&mut self) -> Result<f64, Error> {
        Ok(f64::from_le_bytes(self.take(8)?.try_into().unwrap()))
    }

    fn str_bytes(&mut self) -> Result<&'a str, Error> {
        let len = self.u32()? as usize;
        Ok(std::str::from_utf8(self.take(len)?)?)
    }
}

enum TaggedCell {
    Skip,
    EmptyStyled(u32),
    Float(u32, f64),
    Int(u32, i64),
    Bool(u32, u8),
    Prebuilt(Vec<u8>),
}

fn build_text_suffix(tag: u8, style: u32, text: &str) -> Result<Vec<u8>, Error> {
    let kind = match tag {
        4 => "inlineStr",
        5 => "n",
        6 => "e",
        _ => return Err("unknown text cell tag".into()),
    };
    let mut buf = Vec::with_capacity(text.len() + 48);
    write!(buf, "\" s=\"{style}\" t=\"{kind}\">")?;
    if !text.is_empty() {
        let escaped = quick_xml::escape::escape(text).replace('\r', "&#13;");
        match tag {
            4 => write!(buf, "<is><t xml:space=\"preserve\">{escaped}</t></is>")?,
            5 => write!(buf, "<f>{escaped}</f><v></v>")?,
            6 => write!(buf, "<v>{escaped}</v>")?,
            _ => unreachable!(),
        }
    }
    buf.extend_from_slice(b"</c>");
    Ok(buf)
}

fn read_tagged_cell(cur: &mut Cursor<'_>) -> Result<TaggedCell, Error> {
    let tag = cur.u8()?;
    match tag {
        0 => Ok(TaggedCell::Skip),
        1 => {
            let style = cur.u32()?;
            let val = cur.f64()?;
            Ok(TaggedCell::Float(style, val))
        }
        2 => {
            let style = cur.u32()?;
            let val = cur.i64()?;
            Ok(TaggedCell::Int(style, val))
        }
        3 => {
            let style = cur.u32()?;
            let val = cur.u8()?;
            Ok(TaggedCell::Bool(style, val))
        }
        4..=6 => {
            let style = cur.u32()?;
            let text = cur.str_bytes()?;
            Ok(TaggedCell::Prebuilt(build_text_suffix(tag, style, text)?))
        }
        7 => Ok(TaggedCell::EmptyStyled(cur.u32()?)),
        _ => Err(format!("unknown binary cell tag: {tag}").into()),
    }
}

fn write_g16<W: Write>(out: &mut W, val: f64) -> Result<(), Error> {
    if val == 0.0 {
        out.write_all(if val.is_sign_negative() { b"-0" } else { b"0" })?;
        return Ok(());
    }
    if val.fract() == 0.0 && val.abs() < 1e16 {
        write!(out, "{}", val as i64)?;
        return Ok(());
    }
    // Match Python/openpyxl's `"%.16g" % value` exactly.
    let mut tmp = [0u8; 40];
    let sci = {
        let mut cursor = std::io::Cursor::new(&mut tmp[..]);
        write!(cursor, "{val:.15e}")?;
        let n = cursor.position() as usize;
        std::str::from_utf8(&tmp[..n])?
    };
    let (mantissa, exp_str) = sci.split_once('e').ok_or("scientific format error")?;
    let neg = mantissa.starts_with('-');
    let unsigned = if neg { &mantissa[1..] } else { mantissa };
    let mut digits = [0u8; 16];
    let mut dlen = 0usize;
    for &b in unsigned.as_bytes() {
        if b != b'.' && dlen < 16 {
            digits[dlen] = b;
            dlen += 1;
        }
    }
    while dlen > 1 && digits[dlen - 1] == b'0' {
        dlen -= 1;
    }
    let exp: i32 = exp_str.parse()?;
    if neg {
        out.write_all(b"-")?;
    }
    if !(-4..16).contains(&exp) {
        out.write_all(&digits[0..1])?;
        if dlen > 1 {
            out.write_all(b".")?;
            out.write_all(&digits[1..dlen])?;
        }
        write!(out, "e{exp:+03}")?;
    } else if exp < 0 {
        out.write_all(b"0.")?;
        for _ in 0..(-exp - 1) {
            out.write_all(b"0")?;
        }
        out.write_all(&digits[..dlen])?;
    } else {
        let int_digits = (exp + 1) as usize;
        if dlen <= int_digits {
            out.write_all(&digits[..dlen])?;
            for _ in 0..(int_digits - dlen) {
                out.write_all(b"0")?;
            }
        } else {
            out.write_all(&digits[..int_digits])?;
            out.write_all(b".")?;
            out.write_all(&digits[int_digits..dlen])?;
        }
    }
    Ok(())
}

fn write_tagged_cell<W: Write>(
    out: &mut W,
    col_letter: &[u8],
    row_bytes: &[u8],
    cell: &TaggedCell,
) -> Result<(), Error> {
    match cell {
        TaggedCell::Skip => Ok(()),
        TaggedCell::EmptyStyled(style) => {
            out.write_all(b"<c r=\"")?;
            out.write_all(col_letter)?;
            out.write_all(row_bytes)?;
            write!(out, "\" s=\"{style}\" t=\"n\"></c>")?;
            Ok(())
        }
        TaggedCell::Float(style, val) => {
            out.write_all(b"<c r=\"")?;
            out.write_all(col_letter)?;
            out.write_all(row_bytes)?;
            if val.is_finite() {
                write!(out, "\" s=\"{style}\" t=\"n\"><v>")?;
                write_g16(out, *val)?;
                out.write_all(b"</v></c>")?;
            } else {
                write!(out, "\" s=\"{style}\" t=\"n\"></c>")?;
            }
            Ok(())
        }
        TaggedCell::Int(style, val) => {
            out.write_all(b"<c r=\"")?;
            out.write_all(col_letter)?;
            out.write_all(row_bytes)?;
            write!(out, "\" s=\"{style}\" t=\"n\"><v>{val}</v></c>")?;
            Ok(())
        }
        TaggedCell::Bool(style, val) => {
            out.write_all(b"<c r=\"")?;
            out.write_all(col_letter)?;
            out.write_all(row_bytes)?;
            let b = if *val != 0 { '1' } else { '0' };
            write!(out, "\" s=\"{style}\" t=\"b\"><v>{b}</v></c>")?;
            Ok(())
        }
        TaggedCell::Prebuilt(suffix) => {
            out.write_all(b"<c r=\"")?;
            out.write_all(col_letter)?;
            out.write_all(row_bytes)?;
            out.write_all(suffix)?;
            Ok(())
        }
    }
}

enum ColumnData {
    Float64 {
        val_prefix: Vec<u8>,
        empty_suffix: Vec<u8>,
        nonfinite_suffix: Vec<u8>,
        data_offset: usize,
    },
    Int64 {
        val_prefix: Vec<u8>,
        data_offset: usize,
    },
    Bool {
        true_suffix: Vec<u8>,
        false_suffix: Vec<u8>,
        data_offset: usize,
    },
    DictString {
        empty_suffix: Vec<u8>,
        uniques_xml: Vec<Vec<u8>>,
        codes_offset: usize,
    },
    Mixed(Vec<TaggedCell>),
}

#[inline]
fn format_row_num(mut n: usize, buf: &mut [u8; 16]) -> &[u8] {
    let mut i = buf.len();
    loop {
        i -= 1;
        buf[i] = b'0' + (n % 10) as u8;
        n /= 10;
        if n == 0 {
            break;
        }
    }
    &buf[i..]
}

pub fn write_bin(p: &Value) -> Result<Value, Error> {
    let template_zip = p["template_zip"].as_str().ok_or("missing template_zip")?;
    let sheet_entry = p["sheet_entry"].as_str().ok_or("missing sheet_entry")?;
    let bin_path = p["bin_path"].as_str().ok_or("missing bin_path")?;
    let output_path = p["output_path"].as_str().ok_or("missing output_path")?;

    let raw = std::fs::read(bin_path)?;
    let mut cur = Cursor::new(&raw);
    if cur.take(4)? != b"TBF1" {
        return Err("invalid binary frame magic".into());
    }
    let nrows = cur.u32()? as usize;
    let ncols = cur.u32()? as usize;
    if nrows + 1 > 1_048_576 || ncols > 16_384 {
        return Err("Excel table dimensions exceeded".into());
    }

    let mut header = Vec::with_capacity(ncols);
    for _ in 0..ncols {
        header.push(read_tagged_cell(&mut cur)?);
    }

    let mut columns = Vec::with_capacity(ncols);
    for _ in 0..ncols {
        let col_kind = cur.u8()?;
        match col_kind {
            1 => {
                let style = cur.u32()?;
                let null_style = cur.u32()?;
                let data_offset = cur.pos;
                cur.take(nrows.checked_mul(8).ok_or("float column overflow")?)?;
                let empty_suffix = if null_style != 0 {
                    format!("\" s=\"{null_style}\" t=\"n\"></c>").into_bytes()
                } else {
                    Vec::new()
                };
                columns.push(ColumnData::Float64 {
                    val_prefix: format!("\" s=\"{style}\" t=\"n\"><v>").into_bytes(),
                    empty_suffix,
                    nonfinite_suffix: format!("\" s=\"{style}\" t=\"n\"></c>").into_bytes(),
                    data_offset,
                });
            }
            2 => {
                let style = cur.u32()?;
                let data_offset = cur.pos;
                cur.take(nrows.checked_mul(8).ok_or("int column overflow")?)?;
                columns.push(ColumnData::Int64 {
                    val_prefix: format!("\" s=\"{style}\" t=\"n\"><v>").into_bytes(),
                    data_offset,
                });
            }
            3 => {
                let style = cur.u32()?;
                let data_offset = cur.pos;
                cur.take(nrows)?;
                columns.push(ColumnData::Bool {
                    true_suffix: format!("\" s=\"{style}\" t=\"b\"><v>1</v></c>").into_bytes(),
                    false_suffix: format!("\" s=\"{style}\" t=\"b\"><v>0</v></c>").into_bytes(),
                    data_offset,
                });
            }
            4 => {
                let null_style = cur.u32()?;
                let n_uniques = cur.u32()? as usize;
                let mut uniques_xml = Vec::with_capacity(n_uniques);
                for _ in 0..n_uniques {
                    let tag = cur.u8()?;
                    let style = cur.u32()?;
                    let text = cur.str_bytes()?;
                    uniques_xml.push(build_text_suffix(tag, style, text)?);
                }
                let codes_offset = cur.pos;
                cur.take(nrows.checked_mul(4).ok_or("dict codes overflow")?)?;
                let empty_suffix = if null_style != 0 {
                    format!("\" s=\"{null_style}\" t=\"n\"></c>").into_bytes()
                } else {
                    Vec::new()
                };
                columns.push(ColumnData::DictString {
                    empty_suffix,
                    uniques_xml,
                    codes_offset,
                });
            }
            5 => {
                let mut cells = Vec::with_capacity(nrows);
                for _ in 0..nrows {
                    cells.push(read_tagged_cell(&mut cur)?);
                }
                columns.push(ColumnData::Mixed(cells));
            }
            _ => return Err(format!("unknown binary column kind: {col_kind}").into()),
        }
    }

    let mut archive = ZipArchive::new(File::open(template_zip)?)?;
    let mut sheet_xml = String::new();
    archive
        .by_name(sheet_entry)?
        .read_to_string(&mut sheet_xml)?;
    let (head, tail) = sheet_xml
        .split_once("<sheetData></sheetData>")
        .ok_or("unsupported table skeleton")?;

    let mut zip_writer = ZipWriter::new(BufWriter::with_capacity(
        256 * 1024,
        File::create(output_path)?,
    ));
    for i in 0..archive.len() {
        let member = archive.by_index(i)?;
        if member.name() == sheet_entry {
            continue;
        }
        zip_writer.raw_copy_file(member)?;
    }

    let options = SimpleFileOptions::default()
        .compression_method(CompressionMethod::Deflated)
        .compression_level(Some(1));
    zip_writer.start_file(sheet_entry, options)?;
    {
        let mut out = BufWriter::with_capacity(256 * 1024, &mut zip_writer);
        out.write_all(head.as_bytes())?;
        out.write_all(b"<sheetData>")?;

        let col_letters: Vec<Vec<u8>> = (1..=ncols).map(|c| column(c).into_bytes()).collect();
        let mut row_buf = [0u8; 16];

        // Row 1: header
        out.write_all(b"<row r=\"1\">")?;
        for c in 0..ncols {
            write_tagged_cell(&mut out, &col_letters[c], b"1", &header[c])?;
        }
        out.write_all(b"</row>")?;

        // Rows 2..=nrows+1: data
        for r in 0..nrows {
            let row_bytes = format_row_num(r + 2, &mut row_buf);
            out.write_all(b"<row r=\"")?;
            out.write_all(row_bytes)?;
            out.write_all(b"\">")?;
            for c in 0..ncols {
                let col_letter = &col_letters[c];
                match &columns[c] {
                    ColumnData::Float64 {
                        val_prefix,
                        empty_suffix,
                        nonfinite_suffix,
                        data_offset,
                    } => {
                        let off = data_offset + r * 8;
                        let val = f64::from_le_bytes(raw[off..off + 8].try_into().unwrap());
                        if val.is_nan() {
                            if !empty_suffix.is_empty() {
                                out.write_all(b"<c r=\"")?;
                                out.write_all(col_letter)?;
                                out.write_all(row_bytes)?;
                                out.write_all(empty_suffix)?;
                            }
                        } else if !val.is_finite() {
                            out.write_all(b"<c r=\"")?;
                            out.write_all(col_letter)?;
                            out.write_all(row_bytes)?;
                            out.write_all(nonfinite_suffix)?;
                        } else {
                            out.write_all(b"<c r=\"")?;
                            out.write_all(col_letter)?;
                            out.write_all(row_bytes)?;
                            out.write_all(val_prefix)?;
                            write_g16(&mut out, val)?;
                            out.write_all(b"</v></c>")?;
                        }
                    }
                    ColumnData::Int64 {
                        val_prefix,
                        data_offset,
                    } => {
                        let off = data_offset + r * 8;
                        let val = i64::from_le_bytes(raw[off..off + 8].try_into().unwrap());
                        out.write_all(b"<c r=\"")?;
                        out.write_all(col_letter)?;
                        out.write_all(row_bytes)?;
                        out.write_all(val_prefix)?;
                        write!(out, "{val}")?;
                        out.write_all(b"</v></c>")?;
                    }
                    ColumnData::Bool {
                        true_suffix,
                        false_suffix,
                        data_offset,
                    } => {
                        out.write_all(b"<c r=\"")?;
                        out.write_all(col_letter)?;
                        out.write_all(row_bytes)?;
                        out.write_all(if raw[data_offset + r] != 0 {
                            true_suffix
                        } else {
                            false_suffix
                        })?;
                    }
                    ColumnData::DictString {
                        empty_suffix,
                        uniques_xml,
                        codes_offset,
                    } => {
                        let off = codes_offset + r * 4;
                        let code = i32::from_le_bytes(raw[off..off + 4].try_into().unwrap());
                        if code < 0 {
                            if !empty_suffix.is_empty() {
                                out.write_all(b"<c r=\"")?;
                                out.write_all(col_letter)?;
                                out.write_all(row_bytes)?;
                                out.write_all(empty_suffix)?;
                            }
                        } else {
                            let idx = code as usize;
                            if idx >= uniques_xml.len() {
                                return Err("dict string code out of range".into());
                            }
                            out.write_all(b"<c r=\"")?;
                            out.write_all(col_letter)?;
                            out.write_all(row_bytes)?;
                            out.write_all(&uniques_xml[idx])?;
                        }
                    }
                    ColumnData::Mixed(cells) => {
                        write_tagged_cell(&mut out, col_letter, row_bytes, &cells[r])?;
                    }
                }
            }
            out.write_all(b"</row>")?;
        }

        out.write_all(b"</sheetData>")?;
        out.write_all(tail.as_bytes())?;
        out.flush()?;
    }
    zip_writer.finish()?;
    Ok(json!({"protocol":1,"written":true,"rows":nrows + 1}))
}

/// Only plain numeric body rows cross this boundary. The caller owns the
/// workbook, merges, headers and the style registry, including styled blanks.
pub fn energy_rows(p: &Value) -> Result<Value, Error> {
    let style = u32::try_from(p["style"].as_u64().ok_or("missing energy style")?)?;
    let blocks = p["blocks"].as_array().ok_or("missing energy blocks")?;
    let mut result = Vec::new();
    for (index, block) in blocks.iter().enumerate() {
        let rows = block.as_array().ok_or("expected hourly rows")?;
        let width = rows.first().and_then(Value::as_array).map_or(0, Vec::len);
        if rows.len() != 24 || !(1..=16384).contains(&width) || index * 27 + 26 > 1_048_576 {
            return Err("invalid hourly dimensions".into());
        }
        let columns: Vec<_> = (1..=width).map(column).collect();
        let mut body = Vec::new();
        for (hour, row) in rows.iter().enumerate() {
            let values = row
                .as_array()
                .filter(|v| v.len() == width)
                .ok_or("ragged hourly rows")?;
            let number = (index * 27 + 3 + hour).to_string();
            let mut xml = Vec::new();
            write!(xml, "<row r=\"{number}\">")?;
            for (col, value) in columns.iter().zip(values) {
                let cell = if value.is_null() {
                    TaggedCell::EmptyStyled(style)
                } else {
                    TaggedCell::Float(style, value.as_f64().ok_or("non-numeric energy")?)
                };
                write_tagged_cell(&mut xml, col.as_bytes(), number.as_bytes(), &cell)?;
            }
            xml.extend_from_slice(b"</row>");
            body.push(String::from_utf8(xml)?);
        }
        result.push(body);
    }
    Ok(json!(result))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn energy_rows_keep_blanks_and_block_offsets() {
        let rows = vec![json!([null, 0., 84.67]); 24];
        let values = energy_rows(&json!({"style":4,"blocks":[rows,rows]})).unwrap();
        let first = values[0][0].as_str().unwrap();
        assert!(first.contains(r#"<c r="A3" s="4" t="n"></c>"#));
        assert!(first.contains("<v>0</v>"));
        assert!(values[1][23].as_str().unwrap().contains("C53"));
        assert!(energy_rows(&json!({"style":4,"blocks":[[[1]]]})).is_err());
    }

    #[test]
    fn write_bin_streams_columnar_xlsx_correctly() {
        let dir = tempfile::tempdir().unwrap();
        let tpl = dir.path().join("template.xlsx");
        let bin = dir.path().join("frame.tbf");
        let out = dir.path().join("out.xlsx");

        {
            let mut zw = ZipWriter::new(File::create(&tpl).unwrap());
            let opts = SimpleFileOptions::default().compression_method(CompressionMethod::Deflated);
            zw.start_file("xl/worksheets/sheet1.xml", opts).unwrap();
            zw.write_all(b"<worksheet><sheetData></sheetData></worksheet>")
                .unwrap();
            zw.start_file("meta.txt", opts).unwrap();
            zw.write_all(b"keep").unwrap();
            zw.finish().unwrap();
        }

        let mut payload = Vec::new();
        payload.extend_from_slice(b"TBF1");
        payload.extend_from_slice(&2u32.to_le_bytes()); // nrows = 2
        payload.extend_from_slice(&3u32.to_le_bytes()); // ncols = 3
                                                        // Headers: inlineStr("日期"), inlineStr("时刻"), inlineStr("价格")
        for name in ["日期", "时刻", "价格"] {
            payload.push(4);
            payload.extend_from_slice(&1u32.to_le_bytes());
            payload.extend_from_slice(&(name.len() as u32).to_le_bytes());
            payload.extend_from_slice(name.as_bytes());
        }
        // Col 0: Int64 (style 2)
        payload.push(2);
        payload.extend_from_slice(&2u32.to_le_bytes());
        payload.extend_from_slice(&46023i64.to_le_bytes());
        payload.extend_from_slice(&46024i64.to_le_bytes());
        // Col 1: DictString (null_style=0, 1 unique "00:00", codes [0, -1])
        payload.push(4);
        payload.extend_from_slice(&0u32.to_le_bytes());
        payload.extend_from_slice(&1u32.to_le_bytes());
        payload.push(4);
        payload.extend_from_slice(&3u32.to_le_bytes());
        payload.extend_from_slice(&5u32.to_le_bytes());
        payload.extend_from_slice(b"00:00");
        payload.extend_from_slice(&0i32.to_le_bytes());
        payload.extend_from_slice(&(-1i32).to_le_bytes());
        // Col 2: Float64 (style=4, null_style=4, [312.5, NaN])
        payload.push(1);
        payload.extend_from_slice(&4u32.to_le_bytes());
        payload.extend_from_slice(&4u32.to_le_bytes());
        payload.extend_from_slice(&312.5f64.to_le_bytes());
        payload.extend_from_slice(&f64::NAN.to_le_bytes());
        std::fs::write(&bin, &payload).unwrap();

        let res = write_bin(&json!({
            "template_zip": tpl.to_string_lossy(),
            "sheet_entry": "xl/worksheets/sheet1.xml",
            "bin_path": bin.to_string_lossy(),
            "output_path": out.to_string_lossy(),
        }))
        .unwrap();
        assert_eq!(res["written"], true);
        assert_eq!(res["rows"], 3);

        let mut zip = ZipArchive::new(File::open(&out).unwrap()).unwrap();
        let mut xml = String::new();
        zip.by_name("xl/worksheets/sheet1.xml")
            .unwrap()
            .read_to_string(&mut xml)
            .unwrap();
        assert!(xml.contains("<c r=\"A2\" s=\"2\" t=\"n\"><v>46023</v></c>"));
        assert!(xml.contains(
            "<c r=\"B2\" s=\"3\" t=\"inlineStr\"><is><t xml:space=\"preserve\">00:00</t></is></c>"
        ));
        assert!(xml.contains("<c r=\"C2\" s=\"4\" t=\"n\"><v>312.5</v></c>"));
        assert!(xml.contains("<c r=\"C3\" s=\"4\" t=\"n\"></c>"));
        assert!(!xml.contains("r=\"B3\""));
    }
}
