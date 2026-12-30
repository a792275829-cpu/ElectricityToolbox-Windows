//! Pure-Rust OLE2 / BIFF8 `.xls` in-place cell patcher (1:1 port of `xlspatch.py`).
//!
//! Only overwrites numeric cell payloads in-place (constant record length, zero offset shift)
//! inside the first worksheet (`sheet_idx == 0`), preserving every formula, style, merge, and
//! print setting byte-for-byte.

use std::collections::{HashMap, HashSet};

const FREESECT: u32 = 0xFFFF_FFFF;
const ENDOFCHAIN: u32 = 0xFFFF_FFFE;
const OLE_SIG: [u8; 8] = [0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1];

const REC_BOF: u16 = 0x0809;
const REC_NUMBER: u16 = 0x0203;
const REC_RK: u16 = 0x027E;
const REC_MULRK: u16 = 0x00BD;
const REC_FORMULA: u16 = 0x0006;

fn read_u16(buf: &[u8], off: usize) -> Result<u16, String> {
    let slice = buf
        .get(off..off + 2)
        .ok_or_else(|| "XLS 文件结构不完整（读取 u16 越界）".to_string())?;
    Ok(u16::from_le_bytes([slice[0], slice[1]]))
}

fn read_u32(buf: &[u8], off: usize) -> Result<u32, String> {
    let slice = buf
        .get(off..off + 4)
        .ok_or_else(|| "XLS 文件结构不完整（读取 u32 越界）".to_string())?;
    Ok(u32::from_le_bytes([slice[0], slice[1], slice[2], slice[3]]))
}

fn read_f64(buf: &[u8], off: usize) -> Result<f64, String> {
    let slice = buf
        .get(off..off + 8)
        .ok_or_else(|| "XLS 文件结构不完整（读取 f64 越界）".to_string())?;
    Ok(f64::from_le_bytes([
        slice[0], slice[1], slice[2], slice[3], slice[4], slice[5], slice[6], slice[7],
    ]))
}

struct DirEntry {
    name: String,
    kind: u8,
    start: u32,
    size: usize,
}

pub struct Ole<'a> {
    data: &'a [u8],
    ssz: usize,
    nfat: usize,
    dirstart: u32,
    difat_start: u32,
    ndifat: u32,
    fat: Vec<u32>,
    dirs: Vec<DirEntry>,
}

impl<'a> Ole<'a> {
    pub fn parse(data: &'a [u8]) -> Result<Self, String> {
        if data.len() < 512 || data[..8] != OLE_SIG {
            return Err("不是 OLE2 复合文档（不是 .xls 文件）".into());
        }
        let shift = read_u16(data, 30)? as u32;
        if !(6..=16).contains(&shift) {
            return Err("无效的 OLE2 扇区大小".into());
        }
        let ssz = 1usize << shift;
        let nfat = read_u32(data, 44)? as usize;
        let dirstart = read_u32(data, 48)?;
        let difat_start = read_u32(data, 68)?;
        let ndifat = read_u32(data, 72)?;
        let mut ole = Self {
            data,
            ssz,
            nfat,
            dirstart,
            difat_start,
            ndifat,
            fat: Vec::new(),
            dirs: Vec::new(),
        };
        ole.fat = ole.read_fat()?;
        ole.dirs = ole.read_dirs()?;
        Ok(ole)
    }

    fn soff(&self, sec: u32) -> Result<usize, String> {
        (sec as usize)
            .checked_add(1)
            .and_then(|s| s.checked_mul(self.ssz))
            .ok_or_else(|| "OLE2 扇区偏移溢出".to_string())
    }

    fn read_fat(&self) -> Result<Vec<u32>, String> {
        let mut difat = Vec::with_capacity(109);
        for i in 0..109 {
            difat.push(read_u32(self.data, 76 + i * 4)?);
        }
        let mut sec = self.difat_start;
        let mut guard: u32 = 0;
        let per = self.ssz / 4;
        while sec != ENDOFCHAIN && sec != FREESECT && guard <= self.ndifat {
            let off = self.soff(sec)?;
            if off + self.ssz > self.data.len() {
                break;
            }
            for i in 0..(per - 1) {
                difat.push(read_u32(self.data, off + i * 4)?);
            }
            sec = read_u32(self.data, off + (per - 1) * 4)?;
            guard += 1;
        }
        let max_fat = self.nfat.saturating_mul(per);
        let mut fat = Vec::with_capacity(max_fat.min(65536));
        for s in difat {
            if s == FREESECT || s == ENDOFCHAIN {
                continue;
            }
            if fat.len() >= max_fat {
                break;
            }
            let off = self.soff(s)?;
            if off + self.ssz > self.data.len() {
                break;
            }
            for i in 0..per {
                fat.push(read_u32(self.data, off + i * 4)?);
            }
        }
        Ok(fat)
    }

    fn chain(&self, start: u32) -> Vec<u32> {
        let mut out = Vec::new();
        let mut seen = HashSet::new();
        let mut sec = start;
        while sec != ENDOFCHAIN
            && sec != FREESECT
            && (sec as usize) < self.fat.len()
            && seen.insert(sec)
        {
            out.push(sec);
            sec = self.fat[sec as usize];
        }
        out
    }

    fn read_dirs(&self) -> Result<Vec<DirEntry>, String> {
        let mut dirs = Vec::new();
        for sec in self.chain(self.dirstart) {
            let base = self.soff(sec)?;
            if base + self.ssz > self.data.len() {
                break;
            }
            for i in 0..(self.ssz / 128) {
                let e = base + i * 128;
                let nlen = read_u16(self.data, e + 64)? as usize;
                let name = if (2..=64).contains(&nlen) {
                    let units: Vec<u16> = self.data[e..e + nlen - 2]
                        .chunks_exact(2)
                        .map(|c| u16::from_le_bytes([c[0], c[1]]))
                        .collect();
                    String::from_utf16_lossy(&units)
                } else {
                    String::new()
                };
                dirs.push(DirEntry {
                    name,
                    kind: self.data[e + 66],
                    start: read_u32(self.data, e + 116)?,
                    size: read_u32(self.data, e + 120)? as usize,
                });
            }
        }
        Ok(dirs)
    }

    pub fn find_stream(&self, names: &[&str]) -> Option<(Vec<(usize, usize)>, usize)> {
        for wanted in names {
            for d in &self.dirs {
                if d.kind == 2 && d.name == *wanted {
                    let mut segs = Vec::new();
                    for s in self.chain(d.start) {
                        if let Ok(off) = self.soff(s) {
                            segs.push((off, self.ssz));
                        }
                    }
                    return Some((segs, d.size));
                }
            }
        }
        None
    }

    fn read_stream(&self, segs: &[(usize, usize)], size: usize) -> Vec<u8> {
        let mut buf = Vec::with_capacity(size);
        for &(foff, ln) in segs {
            if foff >= self.data.len() {
                break;
            }
            let end = (foff + ln).min(self.data.len());
            buf.extend_from_slice(&self.data[foff..end]);
            if buf.len() >= size {
                break;
            }
        }
        buf.truncate(size);
        buf
    }
}

/// Encode a number into 4-byte BIFF8 RK format (exact integers or 2-decimal numbers).
pub fn rk_encode(v: f64) -> Option<[u8; 4]> {
    if !v.is_finite() {
        return None;
    }
    let iv = v.round() as i64;
    if (v - iv as f64).abs() < 1e-9 && (-536_870_912..536_870_912).contains(&iv) {
        let raw = (((iv as i32) << 2) | 2) as u32;
        return Some(raw.to_le_bytes());
    }
    let cents = (v * 100.0).round() as i64;
    if (v * 100.0 - cents as f64).abs() < 1e-6 && (-536_870_912..536_870_912).contains(&cents) {
        let raw = (((cents as i32) << 2) | 3) as u32;
        return Some(raw.to_le_bytes());
    }
    None
}

/// Decode a 4-byte BIFF8 RK integer into f64.
pub fn rk_decode(rk: u32) -> f64 {
    if (rk & 2) != 0 {
        let mut v = (rk >> 2) as i32;
        if (v & 0x2000_0000) != 0 {
            v -= 0x4000_0000;
        }
        if (rk & 1) != 0 {
            (v as f64) / 100.0
        } else {
            v as f64
        }
    } else {
        let hi = rk & 0xFFFF_FFFC;
        let mut bytes = [0u8; 8];
        bytes[4..8].copy_from_slice(&hi.to_le_bytes());
        f64::from_le_bytes(bytes)
    }
}

pub fn cell_addr(row: u16, col: u16) -> String {
    let mut s = String::new();
    let mut c = (col as u32) + 1;
    while c > 0 {
        let rem = (c - 1) % 26;
        c = (c - 1) / 26;
        s.insert(0, (b'A' + rem as u8) as char);
    }
    format!("{s}{}", (row as u32) + 1)
}

fn stream_to_file_offset(segs: &[(usize, usize)], off: usize) -> Result<usize, String> {
    let mut acc = 0usize;
    for &(fo, ln) in segs {
        if off < acc + ln {
            return Ok(fo + (off - acc));
        }
        acc += ln;
    }
    Err("偏移超出流范围".into())
}

/// Patch specified `(row0, col0) -> value` cells in the first worksheet of a BIFF8 `.xls`.
pub fn patch_xls(raw: &[u8], updates: &HashMap<(u16, u16), f64>) -> Result<Vec<u8>, String> {
    let ole = Ole::parse(raw)?;
    let Some((segs, size)) = ole.find_stream(&["Workbook", "Book"]) else {
        return Err("找不到 Workbook 流（可能不是 Excel 文件）".into());
    };
    if segs.is_empty() {
        return Err("找不到 Workbook 流（可能不是 Excel 文件）".into());
    }
    let buf = ole.read_stream(&segs, size);
    let mut patches: Vec<(usize, Vec<u8>)> = Vec::new();
    let mut pos = 0usize;
    let mut sheet_idx: i32 = -1;
    let mut ver_ok = false;
    let mut missing: HashSet<(u16, u16)> = updates.keys().copied().collect();

    while pos + 4 <= buf.len() {
        let op = read_u16(&buf, pos)?;
        let ln = read_u16(&buf, pos + 2)? as usize;
        let body = pos + 4;
        if body + ln > buf.len() {
            break;
        }
        if op == REC_BOF && ln >= 4 {
            let ver = read_u16(&buf, body)?;
            let dt = read_u16(&buf, body + 2)?;
            if ver == 1536 {
                ver_ok = true;
            }
            if dt == 16 {
                sheet_idx += 1;
            }
        } else if sheet_idx == 0 {
            if op == REC_RK && ln >= 10 {
                let row = read_u16(&buf, body)?;
                let col = read_u16(&buf, body + 2)?;
                if let Some(&val) = updates.get(&(row, col)) {
                    let rk = rk_encode(val)
                        .ok_or_else(|| format!("单元格 {} 无法用原始精度写入", cell_addr(row, col)))?;
                    patches.push((body + 6, rk.to_vec()));
                    missing.remove(&(row, col));
                }
            } else if op == REC_NUMBER && ln >= 14 {
                let row = read_u16(&buf, body)?;
                let col = read_u16(&buf, body + 2)?;
                if let Some(&val) = updates.get(&(row, col)) {
                    patches.push((body + 6, val.to_le_bytes().to_vec()));
                    missing.remove(&(row, col));
                }
            } else if op == REC_MULRK && ln >= 6 {
                let row = read_u16(&buf, body)?;
                let first = read_u16(&buf, body + 2)?;
                let count = (ln - 6) / 6;
                for i in 0..count {
                    let col = first.saturating_add(i as u16);
                    if let Some(&val) = updates.get(&(row, col)) {
                        let rk = rk_encode(val).ok_or_else(|| {
                            format!("单元格 {} 无法用原始精度写入", cell_addr(row, col))
                        })?;
                        patches.push((body + 4 + i * 6 + 2, rk.to_vec()));
                        missing.remove(&(row, col));
                    }
                }
            }
        }
        pos = body + ln;
    }

    if !ver_ok {
        return Err("仅支持 BIFF8 格式的 .xls（Excel 97 及以上）".into());
    }
    if !missing.is_empty() {
        let mut sorted: Vec<(u16, u16)> = missing.into_iter().collect();
        sorted.sort_unstable();
        let names: Vec<String> = sorted.into_iter().map(|(r, c)| cell_addr(r, c)).collect();
        return Err(format!("模板中找不到这些单元格：{}", names.join("、")));
    }

    let mut out = raw.to_vec();
    for (soff, bytes) in patches {
        for (i, b) in bytes.into_iter().enumerate() {
            let fo = stream_to_file_offset(&segs, soff + i)?;
            if fo >= out.len() {
                return Err("写入偏移超出文件范围".into());
            }
            out[fo] = b;
        }
    }
    Ok(out)
}

/// Count formula records in the first worksheet (for post-write readback verification).
pub fn count_formulas(raw: &[u8]) -> Result<usize, String> {
    let ole = Ole::parse(raw)?;
    let Some((segs, size)) = ole.find_stream(&["Workbook", "Book"]) else {
        return Err("找不到 Workbook 流".into());
    };
    let buf = ole.read_stream(&segs, size);
    let mut pos = 0usize;
    let mut sheet_idx: i32 = -1;
    let mut count = 0usize;
    while pos + 4 <= buf.len() {
        let op = read_u16(&buf, pos)?;
        let ln = read_u16(&buf, pos + 2)? as usize;
        let body = pos + 4;
        if body + ln > buf.len() {
            break;
        }
        if op == REC_BOF && ln >= 4 {
            let dt = read_u16(&buf, body + 2)?;
            if dt == 16 {
                sheet_idx += 1;
            }
        } else if op == REC_FORMULA && sheet_idx == 0 {
            count += 1;
        }
        pos = body + ln;
    }
    Ok(count)
}

/// Read numeric values of requested `(row0, col0)` cells from the first worksheet.
pub fn read_cells(raw: &[u8], cells: &[(u16, u16)]) -> Result<HashMap<(u16, u16), f64>, String> {
    let ole = Ole::parse(raw)?;
    let Some((segs, size)) = ole.find_stream(&["Workbook", "Book"]) else {
        return Err("找不到 Workbook 流".into());
    };
    let buf = ole.read_stream(&segs, size);
    let want: HashSet<(u16, u16)> = cells.iter().copied().collect();
    let mut out = HashMap::new();
    let mut pos = 0usize;
    let mut sheet_idx: i32 = -1;
    while pos + 4 <= buf.len() {
        let op = read_u16(&buf, pos)?;
        let ln = read_u16(&buf, pos + 2)? as usize;
        let body = pos + 4;
        if body + ln > buf.len() {
            break;
        }
        if op == REC_BOF && ln >= 4 {
            let dt = read_u16(&buf, body + 2)?;
            if dt == 16 {
                sheet_idx += 1;
            }
        } else if sheet_idx == 0 {
            if op == REC_RK && ln >= 10 {
                let row = read_u16(&buf, body)?;
                let col = read_u16(&buf, body + 2)?;
                if want.contains(&(row, col)) {
                    out.insert((row, col), rk_decode(read_u32(&buf, body + 6)?));
                }
            } else if op == REC_NUMBER && ln >= 14 {
                let row = read_u16(&buf, body)?;
                let col = read_u16(&buf, body + 2)?;
                if want.contains(&(row, col)) {
                    out.insert((row, col), read_f64(&buf, body + 6)?);
                }
            } else if op == REC_MULRK && ln >= 6 {
                let row = read_u16(&buf, body)?;
                let first = read_u16(&buf, body + 2)?;
                let count = (ln - 6) / 6;
                for i in 0..count {
                    let col = first.saturating_add(i as u16);
                    if want.contains(&(row, col)) {
                        out.insert(
                            (row, col),
                            rk_decode(read_u32(&buf, body + 4 + i * 6 + 2)?),
                        );
                    }
                }
            }
        }
        pos = body + ln;
    }
    Ok(out)
}
