//! Unit tests for the Rust `power_adjust` engine.

use super::calc::{PowerAdjustConfig, hourly_stats, recommend_coefficients, round2_half_up};
use super::parsers::{HourlyMap, extract_decl_alias, infer_company, parse_name_date};
use super::xls_patch::{cell_addr, count_formulas, patch_xls, read_cells, rk_decode, rk_encode};
use chrono::NaiveDate;
use std::collections::HashMap;

fn build_minimal_biff8_xls() -> Vec<u8> {
    // Build a valid minimal OLE2 compound document (sector size 512) with a Workbook stream
    // containing: Workbook BOF, Sheet0 BOF, RK (0,0)=46000, NUMBER (1,9)=1.0, MULRK (2,9..10)=1.0,1.0,
    // FORMULA (3,5), Sheet0 EOF, Workbook EOF.
    let mut wb: Vec<u8> = Vec::new();
    let push_rec = |buf: &mut Vec<u8>, op: u16, body: &[u8]| {
        buf.extend_from_slice(&op.to_le_bytes());
        buf.extend_from_slice(&(body.len() as u16).to_le_bytes());
        buf.extend_from_slice(body);
    };

    // Workbook Globals BOF (ver=0x0600, dt=0x0005)
    push_rec(&mut wb, 0x0809, &[0x00, 0x06, 0x05, 0x00, 0, 0, 0, 0]);
    push_rec(&mut wb, 0x000A, &[]); // EOF

    // Sheet 0 BOF (ver=0x0600, dt=0x0010)
    push_rec(&mut wb, 0x0809, &[0x00, 0x06, 0x10, 0x00, 0, 0, 0, 0]);

    // RK at (0, 0) = 46000
    let mut rk_body = Vec::new();
    rk_body.extend_from_slice(&0u16.to_le_bytes());
    rk_body.extend_from_slice(&0u16.to_le_bytes());
    rk_body.extend_from_slice(&0u16.to_le_bytes()); // xf
    rk_body.extend_from_slice(&rk_encode(46000.0).unwrap());
    push_rec(&mut wb, 0x027E, &rk_body);

    // NUMBER at (1, 9) = 1.0 (J2)
    let mut num_body = Vec::new();
    num_body.extend_from_slice(&1u16.to_le_bytes());
    num_body.extend_from_slice(&9u16.to_le_bytes());
    num_body.extend_from_slice(&0u16.to_le_bytes()); // xf
    num_body.extend_from_slice(&1.0f64.to_le_bytes());
    push_rec(&mut wb, 0x0203, &num_body);

    // MULRK at row=2, first_col=9..10 (J3, K3)
    let mut mulrk_body = Vec::new();
    mulrk_body.extend_from_slice(&2u16.to_le_bytes());
    mulrk_body.extend_from_slice(&9u16.to_le_bytes());
    for _ in 0..2 {
        mulrk_body.extend_from_slice(&0u16.to_le_bytes()); // xf
        mulrk_body.extend_from_slice(&rk_encode(1.0).unwrap());
    }
    mulrk_body.extend_from_slice(&10u16.to_le_bytes()); // last_col
    push_rec(&mut wb, 0x00BD, &mulrk_body);

    // FORMULA record at (3, 5)
    push_rec(&mut wb, 0x0006, &[0u8; 22]);
    // Second FORMULA record at (4, 5)
    push_rec(&mut wb, 0x0006, &[0u8; 22]);

    push_rec(&mut wb, 0x000A, &[]); // Sheet 0 EOF

    let wb_size = wb.len();
    // Pad Workbook to 512 bytes (1 sector)
    let mut wb_sec = vec![0u8; 512];
    wb_sec[..wb_size].copy_from_slice(&wb);

    // Sector layout:
    // Header (512 bytes)
    // Sector 0: FAT
    // Sector 1: Directory
    // Sector 2: Workbook stream
    let mut header = vec![0u8; 512];
    header[..8].copy_from_slice(&[0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1]);
    header[30..32].copy_from_slice(&9u16.to_le_bytes()); // 512-byte sectors
    header[44..48].copy_from_slice(&1u32.to_le_bytes()); // 1 FAT sector
    header[48..52].copy_from_slice(&1u32.to_le_bytes()); // dir start = sector 1
    header[68..72].copy_from_slice(&0xFFFF_FFFEu32.to_le_bytes()); // difat_start = ENDOFCHAIN
    header[72..76].copy_from_slice(&0u32.to_le_bytes()); // ndifat = 0
    for i in 0..109 {
        let val: u32 = if i == 0 { 0 } else { 0xFFFF_FFFF };
        header[76 + i * 4..80 + i * 4].copy_from_slice(&val.to_le_bytes());
    }

    let mut fat = vec![0xFFu8; 512];
    // sec 0 = FATSECT (0xFFFFFFFD), sec 1 = ENDOFCHAIN, sec 2 = ENDOFCHAIN
    fat[0..4].copy_from_slice(&0xFFFF_FFFDu32.to_le_bytes());
    fat[4..8].copy_from_slice(&0xFFFF_FFFEu32.to_le_bytes());
    fat[8..12].copy_from_slice(&0xFFFF_FFFEu32.to_le_bytes());

    let mut dir = vec![0u8; 512];
    // Entry 0: Root Entry (type 5)
    let root_name: Vec<u16> = "Root Entry\0".encode_utf16().collect();
    for (i, u) in root_name.iter().enumerate() {
        dir[i * 2..i * 2 + 2].copy_from_slice(&u.to_le_bytes());
    }
    dir[64..66].copy_from_slice(&((root_name.len() * 2) as u16).to_le_bytes());
    dir[66] = 5;

    // Entry 1: Workbook (type 2, start=2, size=wb_size)
    let e = 128;
    let wb_name: Vec<u16> = "Workbook\0".encode_utf16().collect();
    for (i, u) in wb_name.iter().enumerate() {
        dir[e + i * 2..e + i * 2 + 2].copy_from_slice(&u.to_le_bytes());
    }
    dir[e + 64..e + 66].copy_from_slice(&((wb_name.len() * 2) as u16).to_le_bytes());
    dir[e + 66] = 2;
    dir[e + 116..e + 120].copy_from_slice(&2u32.to_le_bytes());
    dir[e + 120..e + 124].copy_from_slice(&(wb_size as u32).to_le_bytes());

    let mut doc = Vec::with_capacity(2048);
    doc.extend_from_slice(&header);
    doc.extend_from_slice(&fat);
    doc.extend_from_slice(&dir);
    doc.extend_from_slice(&wb_sec);
    doc
}

#[test]
fn rk_encode_decode_roundtrip() {
    for val in [0.0, 1.0, -5.0, 46325.0, 0.94, 1.16, 1.4, -0.65] {
        let enc = rk_encode(val).expect("should encode");
        let dec = rk_decode(u32::from_le_bytes(enc));
        assert!((dec - val).abs() < 1e-9, "val={val}, dec={dec}");
    }
    // 3 decimal places cannot be represented exactly in RK
    assert!(rk_encode(1.234).is_none());
}

#[test]
fn xls_patch_in_place_preserves_length_and_formulas() {
    let raw = build_minimal_biff8_xls();
    assert_eq!(count_formulas(&raw).unwrap(), 2);

    let mut updates = HashMap::new();
    updates.insert((0, 0), 46331.0); // RK
    updates.insert((1, 9), 0.94); // NUMBER
    updates.insert((2, 9), 1.12); // MULRK

    let patched = patch_xls(&raw, &updates).unwrap();
    assert_eq!(patched.len(), raw.len());
    assert_eq!(count_formulas(&patched).unwrap(), 2);

    let cells = read_cells(&patched, &[(0, 0), (1, 9), (2, 9), (2, 10)]).unwrap();
    assert!((cells[&(0, 0)] - 46331.0).abs() < 1e-9);
    assert!((cells[&(1, 9)] - 0.94).abs() < 1e-9);
    assert!((cells[&(2, 9)] - 1.12).abs() < 1e-9);
    assert!((cells[&(2, 10)] - 1.0).abs() < 1e-9);

    // Missing cell returns error naming Excel coordinate
    let mut bad = HashMap::new();
    bad.insert((20, 9), 1.0);
    let err = patch_xls(&raw, &bad).unwrap_err();
    assert!(err.contains("J21"), "unexpected error: {err}");
    assert_eq!(cell_addr(0, 0), "A1");
    assert_eq!(cell_addr(1, 9), "J2");
    assert_eq!(cell_addr(24, 12), "M25");

    // Non-OLE file returns clear error
    assert!(patch_xls(b"not an xls file", &updates).is_err());
}

#[test]
fn round2_half_up_matches_python_decimal() {
    assert_eq!(round2_half_up(1.005), 1.01);
    assert_eq!(round2_half_up(1.015), 1.02);
    assert_eq!(round2_half_up(0.625), 0.63);
    assert_eq!(round2_half_up(-0.005), -0.01);
    assert_eq!(round2_half_up(0.0), 0.0);
    assert_eq!(round2_half_up(-0.0), 0.0);
}

#[test]
fn hourly_stats_and_recommend_tiers_and_sensitivity() {
    let mut da = HourlyMap::new();
    let mut rt = HourlyMap::new();
    // 10 days:
    // h=0: rt > da on 9 days (p_high=0.9 -> hits high >=85% -> 0.7)
    // h=1: rt < da on 6 days (p_low=0.6 -> hits low >=55% -> 1.0)
    // h=2: rt > da on 4 days, rt < da on 5 days, equal on 1 day -> no tier -> 1 + 1.0*(0.5 - 0.4) = 1.10
    for d in 1..=10 {
        let key = format!("2026-10-{d:02}");
        let mut da_row = [Some(100.0); 24];
        let mut rt_row = [Some(100.0); 24];
        da_row[0] = Some(100.0);
        rt_row[0] = Some(if d <= 9 { 120.0 } else { 80.0 });
        da_row[1] = Some(100.0);
        rt_row[1] = Some(if d <= 6 { 80.0 } else { 120.0 });
        da_row[2] = Some(100.0);
        rt_row[2] = Some(if d <= 4 {
            120.0
        } else if d <= 9 {
            80.0
        } else {
            100.0
        });
        da.insert(key.clone(), da_row);
        rt.insert(key, rt_row);
    }

    let stats = hourly_stats(&da, &rt, Some("2026-10-01"), Some("2026-10-10"));
    assert_eq!(stats[0].n, 10);
    assert_eq!(stats[0].n_pos, 9);
    assert!((stats[0].p_high.unwrap() - 0.9).abs() < 1e-9);
    assert_eq!(stats[2].n_mid, 1);

    let cfg = PowerAdjustConfig::default(); // sensitivity=1.0, 5 tiers
    let recs = recommend_coefficients(&stats, &cfg, 0.0);
    assert_eq!(recs[0].coef, Some(0.7));
    assert_eq!(recs[0].tier.as_deref(), Some("实时高≥85%→0.7"));
    assert_eq!(recs[1].coef, Some(1.0));
    assert_eq!(recs[1].tier.as_deref(), Some("实时低≥55%→1"));
    assert_eq!(recs[2].coef, Some(1.1));
    assert!(recs[2].tier.is_none());

    // Clamping test with large negative weather adjustment
    let recs_clamped = recommend_coefficients(&stats, &cfg, -0.5);
    assert_eq!(recs_clamped[0].coef, Some(0.6)); // 0.7 - 0.5 = 0.2 -> clamped to 0.6
}

#[test]
fn filename_metadata_helpers_match_python_reference() {
    assert_eq!(
        parse_name_date("2026.11.5鮀莲短期功率调整.xls"),
        NaiveDate::from_ymd_opt(2026, 11, 5)
    );
    assert_eq!(
        extract_decl_alias("2026.11.4归湖短期功率调整.xls").as_deref(),
        Some("归湖")
    );
    assert_eq!(
        extract_decl_alias("XX_20261103142930_2026.11.4鮀莲短期功率调整.xls").as_deref(),
        Some("鮀莲")
    );
    assert_eq!(infer_company("2026.11.5鮀莲短期功率调整.xls"), "鮀莲");
}

#[test]
fn canonical_station_merges_aliases_without_duplicates() {
    use super::parsers::canonical_station;

    assert_eq!(canonical_station("归湖"), "归湖");
    assert_eq!(canonical_station("华归光伏电站"), "归湖");
    assert_eq!(canonical_station("华归"), "归湖");
    assert_eq!(canonical_station("鮀莲"), "鮀莲");
    assert_eq!(canonical_station("鮀莲光伏电站"), "鮀莲");
    assert_eq!(canonical_station("海风"), "海风");
    assert_eq!(canonical_station("广澳海风场"), "海风");
    assert_eq!(canonical_station("自定义电站"), "自定义电站");
}

#[test]
fn legacy_config_sanitization_strips_obsolete_fields_and_normalizes_stations() {
    use super::sanitize_config_value;
    use serde_json::json;

    let legacy = json!({
        "imports": [
            {
                "company": "华归光伏电站",
                "type": "price",
                "src": "analysis",
                "path": "uploads/p.xlsx",
                "added": "2026-10-01 10:00"
            },
            {
                "company": "广澳海风场",
                "type": "revtpl",
                "path": "uploads/hf.xlsx",
                "added": "2026-10-01 10:01"
            }
        ],
        "sensitivity": 1.2,
        "fetch": {
            "enabled": true,
            "username": "secret-u",
            "password": "secret-p",
            "password_dpapi": "dpapi-blob",
            "unit_id": "abc",
            "ds_id": "def",
            "units": [{"name": "归湖", "unit_id": "u1", "ds_id": "d1"}],
            "company_map": {"广澳海风场": "海风"}
        }
    });

    let cfg = sanitize_config_value(legacy);
    assert_eq!(cfg.sensitivity, 1.2);
    assert_eq!(cfg.imports.len(), 2);
    assert_eq!(cfg.imports[0].company, "归湖");
    assert_eq!(cfg.imports[1].company, "海风");
    assert_eq!(cfg.fetch.stations, vec!["归湖", "鮀莲", "海风"]);

    let serialized = serde_json::to_string(&cfg).unwrap();
    assert!(!serialized.contains("secret-u"));
    assert!(!serialized.contains("secret-p"));
    assert!(!serialized.contains("unit_id"));
    assert!(!serialized.contains("company_map"));
}

fn build_full_decl_biff8_xls(haifeng: bool) -> Vec<u8> {
    let mut wb: Vec<u8> = Vec::new();
    let push_rec = |buf: &mut Vec<u8>, op: u16, body: &[u8]| {
        buf.extend_from_slice(&op.to_le_bytes());
        buf.extend_from_slice(&(body.len() as u16).to_le_bytes());
        buf.extend_from_slice(body);
    };

    // SST strings: 96 quarter-hour labels + "调整系数"
    let mut strings: Vec<String> = Vec::with_capacity(97);
    for h in 0..24 {
        for m in [0, 15, 30, 45] {
            strings.push(format!("{h:02}:{m:02}"));
        }
    }
    strings.push("调整系数".to_string());

    // Workbook Globals BOF
    push_rec(&mut wb, 0x0809, &[0x00, 0x06, 0x05, 0x00, 0, 0, 0, 0]);
    let bs_name = b"Sheet1";
    let bs_body_pos = wb.len() + 4;
    let mut bs = Vec::new();
    bs.extend_from_slice(&0u32.to_le_bytes()); // offset patched later
    bs.extend_from_slice(&0u16.to_le_bytes());
    bs.push(bs_name.len() as u8);
    bs.push(0u8);
    bs.extend_from_slice(bs_name);
    push_rec(&mut wb, 0x0085, &bs);

    let mut sst = Vec::new();
    sst.extend_from_slice(&(strings.len() as u32).to_le_bytes());
    sst.extend_from_slice(&(strings.len() as u32).to_le_bytes());
    for s in &strings {
        let u16s: Vec<u16> = s.encode_utf16().collect();
        sst.extend_from_slice(&(u16s.len() as u16).to_le_bytes());
        sst.push(1u8); // UTF-16LE
        for ch in u16s {
            sst.extend_from_slice(&ch.to_le_bytes());
        }
    }
    push_rec(&mut wb, 0x00FC, &sst);
    push_rec(&mut wb, 0x000A, &[]); // Globals EOF

    let sheet_offset = wb.len() as u32;
    wb[bs_body_pos..bs_body_pos + 4].copy_from_slice(&sheet_offset.to_le_bytes());

    // Sheet0 BOF
    push_rec(&mut wb, 0x0809, &[0x00, 0x06, 0x10, 0x00, 0, 0, 0, 0]);
    // A1 date serial (RK)
    let mut rk = Vec::new();
    rk.extend_from_slice(&0u16.to_le_bytes());
    rk.extend_from_slice(&0u16.to_le_bytes());
    rk.extend_from_slice(&0u16.to_le_bytes());
    rk.extend_from_slice(&rk_encode(46331.0).unwrap());
    push_rec(&mut wb, 0x027E, &rk);

    // Header "调整系数" at col 12 (M1) for haifeng or col 9 (J1) for default
    let coef_col: u16 = if haifeng { 12 } else { 9 };
    let time_col: u16 = if haifeng { 11 } else { 8 };
    let mut lbl = Vec::new();
    lbl.extend_from_slice(&0u16.to_le_bytes());
    lbl.extend_from_slice(&coef_col.to_le_bytes());
    lbl.extend_from_slice(&0u16.to_le_bytes());
    lbl.extend_from_slice(&((strings.len() - 1) as u32).to_le_bytes());
    push_rec(&mut wb, 0x00FD, &lbl);

    // 96 15-minute points in col 1 (rows 1..96)
    for idx in 0..96u16 {
        let mut l = Vec::new();
        l.extend_from_slice(&(idx + 1).to_le_bytes());
        l.extend_from_slice(&1u16.to_le_bytes());
        l.extend_from_slice(&0u16.to_le_bytes());
        l.extend_from_slice(&(idx as u32).to_le_bytes());
        push_rec(&mut wb, 0x00FD, &l);

        let mut n = Vec::new();
        n.extend_from_slice(&(idx + 1).to_le_bytes());
        n.extend_from_slice(&2u16.to_le_bytes());
        n.extend_from_slice(&0u16.to_le_bytes());
        n.extend_from_slice(&10.0f64.to_le_bytes());
        push_rec(&mut wb, 0x0203, &n);
    }

    // 24 hourly rows
    for h in 0..24u16 {
        let mut l = Vec::new();
        l.extend_from_slice(&(h + 1).to_le_bytes());
        l.extend_from_slice(&time_col.to_le_bytes());
        l.extend_from_slice(&0u16.to_le_bytes());
        l.extend_from_slice(&((h * 4) as u32).to_le_bytes());
        push_rec(&mut wb, 0x00FD, &l);

        let mut n = Vec::new();
        n.extend_from_slice(&(h + 1).to_le_bytes());
        n.extend_from_slice(&coef_col.to_le_bytes());
        n.extend_from_slice(&0u16.to_le_bytes());
        n.extend_from_slice(&1.0f64.to_le_bytes());
        push_rec(&mut wb, 0x0203, &n);
    }

    // 3 formula records
    for f_idx in 0..3u16 {
        let mut f = Vec::new();
        f.extend_from_slice(&(f_idx + 1).to_le_bytes());
        f.extend_from_slice(&5u16.to_le_bytes());
        f.extend_from_slice(&0u16.to_le_bytes());
        f.extend_from_slice(&[0u8; 16]);
        push_rec(&mut wb, 0x0006, &f);
    }
    push_rec(&mut wb, 0x000A, &[]); // Sheet0 EOF

    let ssz = 512usize;
    let n_wb_secs = wb.len().div_ceil(ssz).max(8);
    let mut wb_padded = vec![0u8; n_wb_secs * ssz];
    wb_padded[..wb.len()].copy_from_slice(&wb);

    let mut header = vec![0u8; ssz];
    header[0..8].copy_from_slice(&[0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1]);
    header[24..26].copy_from_slice(&0x003Eu16.to_le_bytes());
    header[26..28].copy_from_slice(&0x0003u16.to_le_bytes());
    header[28..30].copy_from_slice(&0xFFFEu16.to_le_bytes());
    header[30..32].copy_from_slice(&9u16.to_le_bytes());
    header[32..34].copy_from_slice(&6u16.to_le_bytes());
    header[44..48].copy_from_slice(&1u32.to_le_bytes());
    header[48..52].copy_from_slice(&1u32.to_le_bytes());
    header[56..60].copy_from_slice(&4096u32.to_le_bytes());
    header[60..64].copy_from_slice(&0xFFFF_FFFEu32.to_le_bytes());
    header[68..72].copy_from_slice(&0xFFFF_FFFEu32.to_le_bytes());
    for i in 0..109 {
        let val: u32 = if i == 0 { 0 } else { 0xFFFF_FFFF };
        header[76 + i * 4..80 + i * 4].copy_from_slice(&val.to_le_bytes());
    }

    let mut fat = vec![0xFFu8; ssz];
    fat[0..4].copy_from_slice(&0xFFFF_FFFDu32.to_le_bytes());
    fat[4..8].copy_from_slice(&0xFFFF_FFFEu32.to_le_bytes());
    for i in 0..n_wb_secs {
        let sec = 2 + i;
        let nxt = if i + 1 < n_wb_secs {
            (sec + 1) as u32
        } else {
            0xFFFF_FFFE
        };
        fat[sec * 4..sec * 4 + 4].copy_from_slice(&nxt.to_le_bytes());
    }

    let mut dir = vec![0u8; ssz];
    let root_name: Vec<u16> = "Root Entry\0".encode_utf16().collect();
    for (i, u) in root_name.iter().enumerate() {
        dir[i * 2..i * 2 + 2].copy_from_slice(&u.to_le_bytes());
    }
    dir[64..66].copy_from_slice(&((root_name.len() * 2) as u16).to_le_bytes());
    dir[66] = 5;
    dir[68..72].copy_from_slice(&0xFFFF_FFFFu32.to_le_bytes());
    dir[72..76].copy_from_slice(&0xFFFF_FFFFu32.to_le_bytes());
    dir[76..80].copy_from_slice(&1u32.to_le_bytes());
    dir[116..120].copy_from_slice(&0xFFFF_FFFEu32.to_le_bytes());

    let e = 128;
    let wb_name: Vec<u16> = "Workbook\0".encode_utf16().collect();
    for (i, u) in wb_name.iter().enumerate() {
        dir[e + i * 2..e + i * 2 + 2].copy_from_slice(&u.to_le_bytes());
    }
    dir[e + 64..e + 66].copy_from_slice(&((wb_name.len() * 2) as u16).to_le_bytes());
    dir[e + 66] = 2;
    dir[e + 68..e + 72].copy_from_slice(&0xFFFF_FFFFu32.to_le_bytes());
    dir[e + 72..e + 76].copy_from_slice(&0xFFFF_FFFFu32.to_le_bytes());
    dir[e + 76..e + 80].copy_from_slice(&0xFFFF_FFFFu32.to_le_bytes());
    dir[e + 116..e + 120].copy_from_slice(&2u32.to_le_bytes());
    dir[e + 120..e + 124].copy_from_slice(&(wb_padded.len() as u32).to_le_bytes());

    let mut doc = Vec::with_capacity(ssz * (3 + n_wb_secs));
    doc.extend_from_slice(&header);
    doc.extend_from_slice(&fat);
    doc.extend_from_slice(&dir);
    doc.extend_from_slice(&wb_padded);
    doc
}

#[test]
fn export_decl_with_overrides_patches_pv_and_haifeng_and_verifies_readback() {
    use super::Session;
    use crate::Config;
    use serde_json::json;

    let tmp = std::env::temp_dir().join(format!("pa-decl-ov-test-{}", crate::new_id()));
    std::fs::create_dir_all(&tmp).unwrap();
    let cfg = Config {
        workspace: tmp.clone(),
        code_root: tmp.clone(),
        python: std::path::PathBuf::from("python"),
    };

    let dir = super::data_dir(&cfg);
    std::fs::create_dir_all(&dir).unwrap();
    let mut imports = vec![];
    for (station, da, rt) in [("归湖", 300, 350), ("海风", 400, 320)] {
        let path = format!("fetchdata_{station}.json");
        let hours = (0..24)
            .map(|h| (h.to_string(), json!({"r":da,"s":rt})))
            .collect::<serde_json::Map<_, _>>();
        std::fs::write(
            dir.join(&path),
            json!({"company":station,"revenue":{"2026-10-01":hours}}).to_string(),
        )
        .unwrap();
        imports.push(
            json!({"company":station,"type":"fetch_data","path":path,"added":"2026-10-02 10:00"}),
        );
    }
    std::fs::write(
        super::config_path(&cfg),
        json!({"imports":imports}).to_string(),
    )
    .unwrap();

    let pv_decl_tpl = tmp.join("2026.11.4归湖短期功率调整.xls");
    std::fs::write(&pv_decl_tpl, build_full_decl_biff8_xls(false)).unwrap();
    let hf_decl_tpl = tmp.join("2026.11.4海风短期功率调整.xls");
    std::fs::write(&hf_decl_tpl, build_full_decl_biff8_xls(true)).unwrap();

    let mut session = Session::default();
    session
        .call(
            &cfg,
            "power_adjust.import",
            &json!({"path": pv_decl_tpl, "ftype": "decl", "company": "归湖"}),
        )
        .unwrap();
    // 1. PV export: night hours fixed to 1.0, except hour 2 explicitly overridden to 0.88, and hour 10 overridden to 1.15
    let pv_out = tmp.join("2026.11.6归湖短期功率调整.xls");
    let res_pv = session
        .call(
            &cfg,
            "power_adjust.export_decl",
            &json!({
                "company": "归湖",
                "pv_night_fixed_one": true,
                "overrides": {"2": 0.88, "10": 1.15},
                "save_path": pv_out,
            }),
        )
        .unwrap();
    assert_eq!(res_pv["verified"], true);
    assert_eq!(res_pv["formula_count"], 3);
    assert_eq!(res_pv["override_count"], 2);
    let pv_bytes = std::fs::read(&pv_out).unwrap();
    let pv_cells = read_cells(&pv_bytes, &[(1, 9), (3, 9), (11, 9), (13, 9)]).unwrap();
    assert!((pv_cells[&(1, 9)] - 1.0).abs() < 1e-6); // hour 0: night fixed 1
    assert!((pv_cells[&(3, 9)] - 0.88).abs() < 1e-6); // hour 2: override wins over night fixed 1
    assert!((pv_cells[&(11, 9)] - 1.15).abs() < 1e-6); // hour 10: override wins over algo 0.6
    assert!((pv_cells[&(13, 9)] - 0.6).abs() < 1e-6); // hour 12: algo 0.6

    session
        .call(
            &cfg,
            "power_adjust.import",
            &json!({"path": hf_decl_tpl, "ftype": "decl", "company": "海风"}),
        )
        .unwrap();

    // 2. Haifeng export: M column (col index 12), 24h all filled, hour 0 NOT forced to 1, hour 5 overridden to 1.25
    let hf_out = tmp.join("2026.11.6海风短期功率调整.xls");
    let res_hf = session
        .call(
            &cfg,
            "power_adjust.export_decl",
            &json!({
                "company": "海风",
                "pv_night_fixed_one": true,
                "overrides": {"5": 1.25},
                "save_path": hf_out,
            }),
        )
        .unwrap();
    assert_eq!(res_hf["verified"], true);
    assert_eq!(res_hf["layout"], "haifeng");
    assert_eq!(res_hf["formula_count"], 3);
    let hf_bytes = std::fs::read(&hf_out).unwrap();
    let hf_cells = read_cells(&hf_bytes, &[(1, 12), (6, 12)]).unwrap();
    assert!((hf_cells[&(1, 12)] - 1.4).abs() < 1e-6); // hour 0: algo 1.4 (not forced to 1)
    assert!((hf_cells[&(6, 12)] - 1.25).abs() < 1e-6); // hour 5: override 1.25

    let _ = std::fs::remove_dir_all(&tmp);
}
