//! Native `rust_xlsxwriter` exporters for probability analysis and recommendation detail tables.

use super::calc::{round4, HourStat, RecRow};
use crate::new_id;
use rust_xlsxwriter::{Format, Workbook};
use std::{fs, path::Path};

fn atomic_save_workbook(wb: &mut Workbook, dest: &Path) -> Result<(), String> {
    let parent = dest.parent().ok_or("无效保存路径")?;
    fs::create_dir_all(parent).map_err(|e| format!("无法创建目标目录：{e}"))?;
    let temp = parent.join(format!(".export-{}.tmp.xlsx", new_id()));
    let write_res = wb.save(&temp).map_err(|e| format!("写入 Excel 失败：{e}"));
    if let Err(err) = write_res {
        let _ = fs::remove_file(&temp);
        return Err(err);
    }
    if let Err(e) = fs::rename(&temp, dest) {
        // Fallback when target already exists on Windows (std::fs::rename replaces on Windows NTFS,
        // but copy+remove handles cross-volume or transient locks gracefully).
        let copy_res = fs::copy(&temp, dest).map(|_| ());
        let _ = fs::remove_file(&temp);
        copy_res.map_err(|_| format!("保存导出文件失败（请确认文件未被 Excel/WPS 打开）：{e}"))?;
    }
    Ok(())
}

/// Export 24-hour probability analysis table to `.xlsx`.
pub fn export_analysis_xlsx(dest: &Path, stats: &[HourStat]) -> Result<(), String> {
    let mut wb = Workbook::new();
    let ws = wb.add_worksheet();
    let _ = ws.set_name("Sheet1");

    let header_fmt = Format::new().set_bold();
    let num4_fmt = Format::new().set_num_format("0.0000");

    let headers = [
        "小时",
        "样本数",
        "实时高次数",
        "实时低次数",
        "中间值次数",
        "实时高概率",
        "实时低概率",
    ];
    for (c, title) in headers.iter().enumerate() {
        ws.write_string_with_format(0, c as u16, *title, &header_fmt)
            .map_err(|e| format!("写入表头失败：{e}"))?;
    }

    for (idx, s) in stats.iter().enumerate() {
        let r = (idx + 1) as u32;
        ws.write_string(r, 0, format!("{}时", s.hour))
            .map_err(|e| e.to_string())?;
        ws.write_number(r, 1, s.n as f64).map_err(|e| e.to_string())?;
        ws.write_number(r, 2, s.n_pos as f64)
            .map_err(|e| e.to_string())?;
        ws.write_number(r, 3, s.n_neg as f64)
            .map_err(|e| e.to_string())?;
        ws.write_number(r, 4, s.n_mid as f64)
            .map_err(|e| e.to_string())?;
        if let Some(v) = round4(s.p_high) {
            ws.write_number_with_format(r, 5, v, &num4_fmt)
                .map_err(|e| e.to_string())?;
        }
        if let Some(v) = round4(s.p_low) {
            ws.write_number_with_format(r, 6, v, &num4_fmt)
                .map_err(|e| e.to_string())?;
        }
    }

    for (c, width) in [(0, 10.0), (1, 10.0), (2, 12.0), (3, 12.0), (4, 12.0), (5, 13.0), (6, 13.0)] {
        let _ = ws.set_column_width(c, width);
    }

    atomic_save_workbook(&mut wb, dest)
}

/// Export coefficient recommendation calculation breakdown to `.xlsx` (with optional overrides).
pub fn export_rec_xlsx(
    dest: &Path,
    recs: &[RecRow],
    overrides: &std::collections::BTreeMap<usize, f64>,
    pv_night_fixed_one: bool,
    is_haifeng: bool,
) -> Result<(), String> {
    let mut wb = Workbook::new();
    let ws = wb.add_worksheet();
    let _ = ws.set_name("Sheet1");

    let header_fmt = Format::new().set_bold();
    let num4_fmt = Format::new().set_num_format("0.0000");
    let num2_fmt = Format::new().set_num_format("0.00");

    let headers = [
        "小时",
        "样本数",
        "实时高概率",
        "实时低概率",
        "均价差(元/MWh)",
        "基础系数",
        "天气附加",
        "算法推荐系数",
        "最终申报系数",
        "系数来源",
    ];
    for (c, title) in headers.iter().enumerate() {
        ws.write_string_with_format(0, c as u16, *title, &header_fmt)
            .map_err(|e| format!("写入表头失败：{e}"))?;
    }

    for (idx, rec) in recs.iter().enumerate() {
        let r = (idx + 1) as u32;
        ws.write_number(r, 0, rec.hour as f64)
            .map_err(|e| e.to_string())?;
        ws.write_number(r, 1, rec.n as f64)
            .map_err(|e| e.to_string())?;
        if let Some(v) = round4(rec.p_high) {
            ws.write_number_with_format(r, 2, v, &num4_fmt)
                .map_err(|e| e.to_string())?;
        }
        if let Some(v) = round4(rec.p_low) {
            ws.write_number_with_format(r, 3, v, &num4_fmt)
                .map_err(|e| e.to_string())?;
        }
        if let Some(v) = round4(rec.avg_spread) {
            ws.write_number_with_format(r, 4, v, &num2_fmt)
                .map_err(|e| e.to_string())?;
        }
        if let Some(v) = round4(rec.base) {
            ws.write_number_with_format(r, 5, v, &num4_fmt)
                .map_err(|e| e.to_string())?;
        }
        if let Some(v) = round4(rec.weather) {
            ws.write_number_with_format(r, 6, v, &num4_fmt)
                .map_err(|e| e.to_string())?;
        }
        let night_fixed = !is_haifeng && pv_night_fixed_one && (rec.hour <= 5 || rec.hour >= 19);
        let algo_coef = if night_fixed { Some(1.0) } else { rec.coef };
        if let Some(v) = round4(algo_coef) {
            ws.write_number_with_format(r, 7, v, &num2_fmt)
                .map_err(|e| e.to_string())?;
        }
        let final_coef = overrides.get(&rec.hour).copied().or(algo_coef);
        if let Some(v) = round4(final_coef) {
            ws.write_number_with_format(r, 8, v, &num2_fmt)
                .map_err(|e| e.to_string())?;
        }
        let source_note = if overrides.contains_key(&rec.hour) {
            "人工微调".to_string()
        } else if night_fixed {
            "光伏夜间固定1".to_string()
        } else if let Some(tier) = &rec.tier {
            tier.clone()
        } else {
            "灵敏度公式".to_string()
        };
        ws.write_string(r, 9, &source_note)
            .map_err(|e| e.to_string())?;
    }

    for (c, width) in [
        (0, 8.0),
        (1, 10.0),
        (2, 13.0),
        (3, 13.0),
        (4, 15.0),
        (5, 12.0),
        (6, 12.0),
        (7, 14.0),
        (8, 14.0),
        (9, 22.0),
    ] {
        let _ = ws.set_column_width(c, width);
    }

    atomic_save_workbook(&mut wb, dest)
}
