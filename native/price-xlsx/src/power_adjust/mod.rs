//! Power Adjust Assistant (功率调整助手) native Rust engine & RPC dispatcher.

pub mod calc;
pub mod parsers;
pub mod station_book;
pub mod xls_patch;
pub mod xlsx_export;

#[cfg(test)]
mod tests;

use crate::{Config, new_id, service_config, service_process};
use calc::{
    FetchConfig, ImportItem, PowerAdjustConfig, ProbTier, ProbTiers, default_prob_tiers,
    default_weather_table, hourly_stats, recommend_coefficients,
};
use chrono::{Days, Local, NaiveDate};
use parsers::{
    DECL_SUFFIX, DeclInfo, HourlyMap, PriceData, canonical_station, extract_decl_alias,
    infer_company, load_fetch_data, parse_date_str, parse_decl_file, parse_name_date,
    revenue_to_price,
};
use serde_json::{Map, Value, json};
use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    fs,
    io::Write,
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

const SHARED_DECL: &str = "三站共用";
const DECL_STATIONS: [&str; 3] = ["归湖", "鮀莲", "海风"];

#[derive(Default)]
pub struct Session {
    loaded_root: Option<PathBuf>,
    sheet_errors: BTreeMap<String, String>,
    config: PowerAdjustConfig,
    price: BTreeMap<String, PriceData>,
    decl: BTreeMap<String, Vec<DeclInfo>>,
    data_stations: BTreeSet<String>,
}

fn data_dir(cfg: &Config) -> PathBuf {
    cfg.data_root()
        .join("modules")
        .join("analysis")
        .join("power_adjust")
}

fn config_path(cfg: &Config) -> PathBuf {
    data_dir(cfg).join("config.json")
}

fn uploads_dir(cfg: &Config) -> PathBuf {
    data_dir(cfg).join("uploads")
}

fn resolve_item_path(base: &Path, raw: &str) -> PathBuf {
    let p = Path::new(raw);
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        base.join(raw)
    }
}

fn relativize_item_path(base: &Path, abs: &Path) -> String {
    if let Ok(rel) = abs.strip_prefix(base) {
        return rel.to_string_lossy().replace('\\', "/");
    }
    abs.to_string_lossy().into_owned()
}

pub(crate) fn sanitize_config_value(mut v: Value) -> PowerAdjustConfig {
    if let Some(obj) = v.as_object_mut() {
        obj.remove("risk_table");
        if let Some(fetch) = obj.get_mut("fetch").and_then(Value::as_object_mut) {
            for obsolete in [
                "username",
                "password",
                "password_dpapi",
                "units",
                "company_map",
                "unit_id",
                "ds_id",
            ] {
                fetch.remove(obsolete);
            }
        }
    }
    let mut cfg = serde_json::from_value::<PowerAdjustConfig>(v).unwrap_or_default();
    for item in &mut cfg.imports {
        let canon = canonical_station(&item.company);
        if !canon.is_empty() {
            item.company = canon;
        }
    }
    let mut norm_stations: Vec<String> = Vec::new();
    for st in &cfg.fetch.stations {
        let canon = canonical_station(st);
        if matches!(canon.as_str(), "归湖" | "鮀莲" | "海风") && !norm_stations.contains(&canon)
        {
            norm_stations.push(canon);
        }
    }
    if norm_stations.is_empty() {
        norm_stations = vec!["归湖".into(), "鮀莲".into(), "海风".into()];
    }
    cfg.fetch.stations = norm_stations;
    cfg
}

fn load_config_from_disk(cfg: &Config) -> PowerAdjustConfig {
    let path = config_path(cfg);
    if !path.is_file() {
        return PowerAdjustConfig::default();
    }
    match fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
    {
        Some(v) => sanitize_config_value(v),
        None => PowerAdjustConfig::default(),
    }
}

fn save_config_to_disk(cfg: &Config, pa_cfg: &PowerAdjustConfig) -> Result<(), String> {
    let val = serde_json::to_value(pa_cfg).map_err(|e| format!("序列化配置失败：{e}"))?;
    service_config::save(&config_path(cfg), &val)?;
    Ok(())
}

fn price_src_label(src: &str) -> &'static str {
    match src {
        "fetch" => "在线抓取",
        _ => "未知来源",
    }
}

fn merge_hourly(base: &mut HourlyMap, overlay: &HourlyMap) {
    for (day, hours) in overlay {
        let target = base.entry(day.clone()).or_insert([None; 24]);
        for h in 0..24 {
            if let Some(v) = hours[h] {
                target[h] = Some(v);
            }
        }
    }
}

fn paired_hours(pd: &PriceData, day: &str) -> u32 {
    let (Some(da), Some(rt)) = (pd.da.get(day), pd.rt.get(day)) else {
        return 0;
    };
    (0..24).fold(0, |mask, h| {
        if da[h].is_some_and(f64::is_finite) && rt[h].is_some_and(f64::is_finite) {
            mask | (1 << h)
        } else {
            mask
        }
    })
}

fn declaration_warning(
    pd: &PriceData,
    company: &str,
    start: Option<&str>,
    end: &str,
) -> Result<Option<String>, String> {
    let first = start
        .or_else(|| pd.da.keys().chain(pd.rt.keys()).min().map(String::as_str))
        .and_then(parse_date_str)
        .ok_or("缺少起始日期")?;
    let last = parse_date_str(end).ok_or("缺少结束日期")?;
    let mut gaps = Vec::new();
    let mut complete = 0;
    let mut samples = [0usize; 24];
    if first > last {
        return Err("所选区间没有可用的历史电价".into());
    }
    let mut day = first;
    while day <= last {
        let mask = paired_hours(pd, &day.to_string());
        for (h, count) in samples.iter_mut().enumerate() {
            if mask & (1 << h) != 0 {
                *count += 1;
            }
        }
        if mask == 0 {
            let from = day;
            while day < last {
                let next = day.succ_opt().ok_or("日期范围无效")?;
                if paired_hours(pd, &next.to_string()) != 0 {
                    break;
                }
                day = next;
            }
            gaps.push(if from == day {
                format!("{day} 全天")
            } else {
                format!("{from} 至 {day} 全天")
            });
        } else if mask.count_ones() < 24 {
            let missing = (0..24)
                .filter(|h| mask & (1 << h) == 0)
                .map(|h| format!("{h:02}"))
                .collect::<Vec<_>>()
                .join("、");
            gaps.push(format!("{day} 缺 {missing} 时"));
        } else {
            complete += 1;
        }
        if day == last {
            break;
        }
        day = day.succ_opt().ok_or("日期范围无效")?;
    }
    if gaps.is_empty() {
        return Ok(None);
    }
    let total = (last - first).num_days() + 1;
    let min = samples.iter().min().copied().unwrap_or_default();
    let max = samples.iter().max().copied().unwrap_or_default();
    Ok(Some(format!(
        "「{company}」{first} 至 {last}，完整 {complete}/{total} 天，各时段有效样本 {min}–{max} 天。\n日前或实时电价缺失：\n{}",
        gaps.join("\n")
    )))
}

fn parse_overrides(params: &Value) -> Result<BTreeMap<usize, f64>, String> {
    let mut map = BTreeMap::new();
    let Some(obj) = params.get("overrides").and_then(Value::as_object) else {
        return Ok(map);
    };
    for (k, v) in obj {
        let h = k
            .trim()
            .parse::<usize>()
            .map_err(|_| format!("无效的微调时段：{k}"))?;
        if h >= 24 {
            return Err(format!("微调时段超出 0–23 范围：{h}"));
        }
        let val = v
            .as_f64()
            .or_else(|| v.as_str().and_then(|s| s.trim().parse::<f64>().ok()))
            .ok_or_else(|| format!("{h}时微调系数不是有效数值"))?;
        if !val.is_finite() || val <= 0.0 || val > 5.0 {
            return Err(format!("{h}时微调系数超出有效范围 (0, 5]：{val}"));
        }
        map.insert(h, calc::round4(Some(val)).unwrap_or(val));
    }
    Ok(map)
}

fn atomic_write_bytes(dest: &Path, bytes: &[u8]) -> Result<(), String> {
    let parent = dest.parent().ok_or("无效保存路径")?;
    fs::create_dir_all(parent).map_err(|e| format!("无法创建目标目录：{e}"))?;
    let temp = parent.join(format!(".export-{}.tmp", new_id()));
    let write_res = (|| -> std::io::Result<()> {
        let mut f = fs::File::create_new(&temp)?;
        f.write_all(bytes)?;
        f.sync_all()?;
        Ok(())
    })();
    if let Err(e) = write_res {
        let _ = fs::remove_file(&temp);
        return Err(format!("写入文件失败：{e}"));
    }
    if let Err(e) = fs::rename(&temp, dest) {
        let copy_res = fs::copy(&temp, dest).map(|_| ());
        let _ = fs::remove_file(&temp);
        copy_res.map_err(|_| format!("保存文件失败（请确认文件未被占用）：{e}"))?;
    }
    Ok(())
}

fn run_export_templates_py(cfg: &Config, payload: &Value) -> Result<Value, String> {
    let script = cfg
        .code_root
        .join("modules")
        .join("analysis")
        .join("power_adjust")
        .join("export_templates.py");
    if !script.is_file() {
        return Err(format!("找不到模板导出脚本：{}", script.display()));
    }
    let mut cmd = Command::new(&cfg.python);
    cmd.args(["-u", "-B"])
        .arg(&script)
        .current_dir(&cfg.workspace)
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    service_process::hide_console(&mut cmd);
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("无法启动模板导出进程：{e}"))?;
    if let Some(mut stdin) = child.stdin.take() {
        serde_json::to_writer(&mut stdin, payload).map_err(|e| format!("写入导出参数失败：{e}"))?;
    }
    let out = child
        .wait_with_output()
        .map_err(|e| format!("等待模板导出进程失败：{e}"))?;
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    let parsed: Option<Value> = stdout
        .lines()
        .rev()
        .find(|line| !line.trim().is_empty())
        .and_then(|line| serde_json::from_str(line).ok());
    if !out.status.success() {
        if let Some(ref v) = parsed {
            if let Some(err) = v["error"].as_str() {
                return Err(err.to_string());
            }
        }
        let msg = stderr.trim();
        return Err(if msg.is_empty() {
            format!("模板导出失败（退出码 {}）", out.status.code().unwrap_or(-1))
        } else {
            format!("模板导出失败：{msg}")
        });
    }
    match parsed {
        Some(v) => {
            if let Some(err) = v["error"].as_str() {
                Err(err.to_string())
            } else {
                Ok(v)
            }
        }
        None => Err("模板导出未返回有效结果".into()),
    }
}

impl Session {
    fn ensure_loaded(&mut self, cfg: &Config) {
        let root = data_dir(cfg);
        if self.loaded_root.as_ref() != Some(&root) {
            self.reload(cfg);
        }
    }

    pub fn reload(&mut self, cfg: &Config) {
        let base = data_dir(cfg);
        self.loaded_root = Some(base.clone());
        self.config = load_config_from_disk(cfg);
        self.price.clear();
        self.sheet_errors.clear();
        self.decl.clear();
        self.data_stations.clear();
        // Only Qingneng caches may supply observations. Ignore legacy workbook entries.
        for item in &self.config.imports {
            let path = resolve_item_path(&base, &item.path);
            let item_comp = canonical_station(&item.company);
            match item.ftype.as_str() {
                "fetch_data" => {
                    let data = load_fetch_data(&path);
                    if let Err(error) = &data {
                        self.sheet_errors.insert(item_comp.clone(), error.clone());
                    }
                    if let Ok((fcomp, frev)) = data {
                        let comp = canonical_station(&fcomp);
                        if comp.is_empty() || (!item_comp.is_empty() && item_comp != comp) {
                            self.sheet_errors
                                .insert(item_comp, "数据表场站不匹配".into());
                            continue;
                        }
                        self.data_stations.insert(comp.clone());
                        let (da, rt) = revenue_to_price(&frev);
                        if !da.is_empty() || !rt.is_empty() {
                            let entry = self.price.entry(comp).or_insert_with(|| PriceData {
                                da: HourlyMap::new(),
                                rt: HourlyMap::new(),
                                src: "fetch".into(),
                                path: String::new(),
                            });
                            merge_hourly(&mut entry.da, &da);
                            merge_hourly(&mut entry.rt, &rt);
                            entry.path = path.to_string_lossy().into_owned();
                        }
                    }
                }
                "decl" => {
                    if let Ok(info) = parse_decl_file(&path) {
                        if item_comp == SHARED_DECL {
                            for station in DECL_STATIONS {
                                self.decl.insert(station.into(), vec![info.clone()]);
                            }
                            continue;
                        }
                        let comp = if item_comp.is_empty() {
                            "未命名".to_string()
                        } else {
                            item_comp
                        };
                        let lst = self.decl.entry(comp).or_default();
                        lst.retain(|it| it.path != info.path);
                        lst.push(info);
                    }
                }
                _ => continue,
            }
        }
    }

    pub fn state_json(&mut self, cfg: &Config) -> Value {
        self.ensure_loaded(cfg);
        let base = data_dir(cfg);
        let mut comps: BTreeSet<String> = BTreeSet::new();
        comps.extend(self.price.keys().cloned());
        comps.extend(self.decl.keys().cloned());
        comps.extend(self.data_stations.iter().cloned());

        // Stable ordering: 归湖, 鮀莲, 海风 first, then any custom stations alphabetically
        let mut ordered_comps: Vec<String> = Vec::new();
        for std_name in ["归湖", "鮀莲", "海风"] {
            if comps.remove(std_name) {
                ordered_comps.push(std_name.to_string());
            }
        }
        ordered_comps.extend(comps);

        let imports_view: Vec<Value> = self
            .config
            .imports
            .iter()
            .enumerate()
            .filter(|(_, it)| matches!(it.ftype.as_str(), "decl" | "fetch_data"))
            .map(|(i, it)| {
                let abs = resolve_item_path(&base, &it.path);
                let filename = abs
                    .file_name()
                    .unwrap_or_default()
                    .to_string_lossy()
                    .into_owned();
                json!({
                    "index": i,
                    "company": canonical_station(&it.company),
                    "type": it.ftype,
                    "src": it.src,
                    "path": abs.to_string_lossy(),
                    "rel_path": it.path,
                    "filename": filename,
                    "added": it.added,
                    "alias": it.alias,
                    "exists": abs.is_file(),
                })
            })
            .collect();

        let mut price_src = Map::new();
        let mut price_range = Map::new();
        for (c, pd) in &self.price {
            price_src.insert(c.clone(), json!(price_src_label(&pd.src)));
            let common: Vec<&String> = pd
                .da
                .keys()
                .filter(|k| paired_hours(pd, k).count_ones() == 24)
                .collect();
            price_range.insert(
                c.clone(),
                json!({
                    "min": common.first().copied(),
                    "max": common.last().copied(),
                    "days": common.len(),
                    "dates": common,
                }),
            );
        }

        let decl_files: Map<String, Value> = self
            .decl
            .iter()
            .map(|(c, v)| {
                let names: Vec<String> = v
                    .iter()
                    .map(|d| {
                        Path::new(&d.path)
                            .file_name()
                            .unwrap_or_default()
                            .to_string_lossy()
                            .into_owned()
                    })
                    .collect();
                (c.clone(), json!(names))
            })
            .collect();

        let decl_layout: Map<String, Value> = self
            .decl
            .iter()
            .filter_map(|(c, v)| v.last().map(|d| (c.clone(), json!(d.layout))))
            .collect();

        let has_data = !self.data_stations.is_empty();

        json!({
            "imports": imports_view,
            "_sheet_errors": self.sheet_errors,
            "sensitivity": self.config.sensitivity,
            "coef_min": self.config.coef_min,
            "coef_max": self.config.coef_max,
            "weather_table": self.config.weather_table,
            "prob_tiers": self.config.prob_tiers,
            "fetch": self.config.fetch,
            "companies": ordered_comps,
            "has_data": has_data,
            "_price": self.price.keys().map(|k| (k.clone(), json!(true))).collect::<Map<_, _>>(),
            "_decl": self.decl.keys().map(|k| (k.clone(), json!(true))).collect::<Map<_, _>>(),
            "_price_src": price_src,
            "_price_range": price_range,
            "_decl_files": decl_files,
            "_decl_layout": decl_layout,
            "data_dir": base.to_string_lossy(),
        })
    }

    fn import_single(
        &mut self,
        cfg: &Config,
        source: &Path,
        company_in: &str,
        link_company: &str,
    ) -> Result<(String, String), String> {
        if !source.is_file() {
            return Err(format!("文件不存在：{}", source.display()));
        }
        let base = data_dir(cfg);
        let udir = uploads_dir(cfg);
        fs::create_dir_all(&udir).map_err(|e| format!("无法创建 uploads 目录：{e}"))?;

        let orig_name = source
            .file_name()
            .unwrap_or_default()
            .to_string_lossy()
            .into_owned();
        let canon_in = canonical_station(company_in);
        let canon_link = canonical_station(link_company);

        let stamp = Local::now().format("%Y%m%d%H%M%S").to_string();
        let prefix = if canon_in.is_empty() {
            "import"
        } else {
            canon_in.as_str()
        };
        let mut dest = udir.join(format!("{prefix}_{stamp}_{orig_name}"));
        let mut seq = 1usize;
        while dest.exists() {
            dest = udir.join(format!("{prefix}_{stamp}_{seq}_{orig_name}"));
            seq += 1;
        }
        fs::copy(source, &dest).map_err(|e| format!("复制文件失败：{e}"))?;

        let now_str = Local::now().format("%Y-%m-%d %H:%M").to_string();
        let rel = relativize_item_path(&base, &dest);

        let outcome: Result<(String, String), String> = (|| {
            let parsed = parse_decl_file(&dest)?;
            if parsed.point_count < 90 {
                return Err("不像申报表：未找到96个15分钟点".into());
            }
            let company = if !canon_link.is_empty() {
                canon_link.clone()
            } else if !canon_in.is_empty() {
                canon_in.clone()
            } else {
                let inf = canonical_station(&infer_company(&orig_name));
                if inf.is_empty() {
                    "未命名".into()
                } else {
                    inf
                }
            };
            let shared = DECL_STATIONS.contains(&company.as_str()) || company == SHARED_DECL;
            self.config.imports.retain(|it| {
                it.ftype != "decl" || if shared {
                    it.company != SHARED_DECL && !DECL_STATIONS.contains(&it.company.as_str())
                } else {
                    it.company != company
                }
            });
            let detail = format!(
                "{} 96点{}个/小时{}个",
                parsed.date.as_deref().unwrap_or("日期未知"),
                parsed.point_count,
                parsed.hour_count
            );
            self.config.imports.push(ImportItem {
                company: if shared { SHARED_DECL.into() } else { company.clone() },
                ftype: "decl".into(),
                src: None,
                path: rel,
                added: now_str,
                alias: if shared { None } else { extract_decl_alias(&orig_name) },
            });
            Ok((company.clone(), format!("{company}：{detail}")))
        })();

        if outcome.is_err() {
            let _ = fs::remove_file(&dest);
        }
        outcome
    }

    fn analyze_inner(
        &self,
        company_raw: &str,
        start_raw: Option<&str>,
        end_raw: Option<&str>,
    ) -> Result<
        (
            Vec<calc::HourStat>,
            Option<String>,
            String,
            &'static str,
            usize,
        ),
        String,
    > {
        let company = canonical_station(company_raw);
        let pd = self
            .price
            .get(&company)
            .ok_or_else(|| "该场站暂无电价数据，请先从清能获取数据".to_string())?;
        if pd.da.is_empty() || pd.rt.is_empty() {
            return Err("该场站暂无完整日前/实时电价数据".into());
        }
        let parse_bound = |raw: Option<&str>| {
            raw.filter(|v| !v.trim().is_empty())
                .map(|v| {
                    parse_date_str(v)
                        .map(|d| d.to_string())
                        .ok_or("日期无效，请使用 YYYY-MM-DD")
                })
                .transpose()
        };
        let start = parse_bound(start_raw)?;
        let end = parse_bound(end_raw)?
            .or_else(|| pd.da.keys().chain(pd.rt.keys()).max().cloned())
            .ok_or_else(|| "该场站没有可用的日期数据".to_string())?;
        if start.as_ref().is_some_and(|s| s > &end) {
            return Err("开始日期不能晚于结束日期".into());
        }

        let sample_days = pd
            .da
            .keys()
            .filter(|d| {
                start.as_deref().is_none_or(|s| d.as_str() >= s)
                    && d.as_str() <= end.as_str()
                    && paired_hours(pd, d) != 0
            })
            .count();

        let stats = hourly_stats(&pd.da, &pd.rt, start.as_deref(), Some(end.as_str()));
        let src = price_src_label(&pd.src);
        Ok((stats, start, end, src, sample_days))
    }

    #[allow(clippy::type_complexity)]
    fn recommend_inner(
        &self,
        cfg: &Config,
        company_raw: &str,
        start_raw: Option<&str>,
        end_raw: Option<&str>,
        weather: &str,
        extra: f64,
    ) -> Result<
        (
            Vec<calc::RecRow>,
            Option<String>,
            String,
            f64,
            &'static str,
            usize,
            Option<PathBuf>,
            String,
            String,
        ),
        String,
    > {
        let company = canonical_station(company_raw);
        let (stats, start, end, src, sample_days) =
            self.analyze_inner(&company, start_raw, end_raw)?;
        let wadj = self
            .config
            .weather_table
            .get(weather)
            .copied()
            .unwrap_or(0.0)
            + extra;
        let recs = recommend_coefficients(&stats, &self.config, wadj);
        let base = data_dir(cfg);

        let template = self.config.imports.iter().rev().find(|item| {
            item.ftype == "decl" && (item.company == company
                || (item.company == SHARED_DECL && DECL_STATIONS.contains(&company.as_str())))
        });
        let decl_path = template.map(|item| resolve_item_path(&base, &item.path));
        let label = company.as_str();
        let target_day = Local::now()
            .date_naive()
            .checked_add_days(Days::new(2))
            .unwrap_or_else(|| Local::now().date_naive());
        let suggested_name = format!(
            "{}.{}.{}{}{}.xlsx",
            target_day.format("%Y"),
            target_day.format("%-m"),
            target_day.format("%-d"),
            label,
            DECL_SUFFIX
        );
        let layout = self
            .decl
            .get(&company)
            .and_then(|v| v.last())
            .map(|d| d.layout.clone())
            .unwrap_or_else(|| {
                if company == "海风" {
                    "haifeng".into()
                } else {
                    "default".into()
                }
            });

        Ok((
            recs,
            start,
            end,
            wadj,
            src,
            sample_days,
            decl_path,
            suggested_name,
            layout,
        ))
    }

    pub fn call(&mut self, cfg: &Config, method: &str, params: &Value) -> Result<Value, String> {
        match method {
            "power_adjust.state" => Ok(self.state_json(cfg)),
            "power_adjust.reload" => {
                self.reload(cfg);
                Ok(self.state_json(cfg))
            }
            "power_adjust.import" => {
                self.ensure_loaded(cfg);
                let path_str = params["path"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or("请选择要导入的文件")?;
                let ftype = params["ftype"]
                    .as_str()
                    .or_else(|| params["type"].as_str())
                    .ok_or("缺少导入类型")?;
                if ftype != "decl" {
                    return Err("仅支持绑定申报表模板".into());
                }
                let company_in = params["company"].as_str().unwrap_or("").trim();
                let link_company = params["link_company"].as_str().unwrap_or("").trim();
                let source = service_config::expand(path_str);
                let (company, detail) =
                    self.import_single(cfg, &source, company_in, link_company)?;
                save_config_to_disk(cfg, &self.config)?;
                self.reload(cfg);
                Ok(json!({
                    "company": company,
                    "type": ftype,
                    "detail": detail,
                    "state": self.state_json(cfg),
                }))
            }
            "power_adjust.analyze" => {
                self.ensure_loaded(cfg);
                let company = canonical_station(params["company"].as_str().unwrap_or(""));
                let (stats, start, end, src, sample_days) =
                    self.analyze_inner(&company, params["start"].as_str(), params["end"].as_str())?;
                Ok(json!({
                    "company": company,
                    "start": start,
                    "end": end,
                    "src": src,
                    "sample_days": sample_days,
                    "stats": stats,
                }))
            }
            "power_adjust.recommend" => {
                self.ensure_loaded(cfg);
                let company = canonical_station(params["company"].as_str().unwrap_or(""));
                let weather = params["weather"].as_str().unwrap_or("晴");
                let extra = params["extra"].as_f64().unwrap_or(0.0);
                let (
                    recs,
                    start,
                    end,
                    wadj,
                    src,
                    sample_days,
                    decl_path,
                    suggested_name,
                    decl_layout,
                ) = self.recommend_inner(
                    cfg,
                    &company,
                    params["start"].as_str(),
                    params["end"].as_str(),
                    weather,
                    extra,
                )?;
                let decl_file = decl_path.as_ref().map(|p| {
                    p.file_name()
                        .unwrap_or_default()
                        .to_string_lossy()
                        .into_owned()
                });
                Ok(json!({
                    "company": company,
                    "start": start,
                    "end": end,
                    "sens": self.config.sensitivity,
                    "wadj": wadj,
                    "weather": weather,
                    "src": src,
                    "sample_days": sample_days,
                    "suggested_name": suggested_name,
                    "decl_file": decl_file,
                    "decl_layout": decl_layout,
                    "recs": recs,
                }))
            }
            "power_adjust.export_analysis" => {
                self.ensure_loaded(cfg);
                let company = canonical_station(params["company"].as_str().unwrap_or(""));
                let save_path = params["save_path"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or("请指定导出保存路径")?;
                let (stats, _, _, _, _) =
                    self.analyze_inner(&company, params["start"].as_str(), params["end"].as_str())?;
                let dest = service_config::expand(save_path);
                xlsx_export::export_analysis_xlsx(&dest, &stats)?;
                Ok(json!({"ok": true, "path": dest.to_string_lossy()}))
            }
            "power_adjust.export_rec" => {
                self.ensure_loaded(cfg);
                let company = canonical_station(params["company"].as_str().unwrap_or(""));
                let weather = params["weather"].as_str().unwrap_or("晴");
                let extra = params["extra"].as_f64().unwrap_or(0.0);
                let pv_night_fixed_one = params["pv_night_fixed_one"].as_bool().unwrap_or(true);
                let overrides = parse_overrides(params)?;
                let save_path = params["save_path"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or("请指定导出保存路径")?;
                let (recs, _, _, _, _, _, _, _, _) = self.recommend_inner(
                    cfg,
                    &company,
                    params["start"].as_str(),
                    params["end"].as_str(),
                    weather,
                    extra,
                )?;
                let is_haifeng = company == "海风";
                let dest = service_config::expand(save_path);
                xlsx_export::export_rec_xlsx(
                    &dest,
                    &recs,
                    &overrides,
                    pv_night_fixed_one,
                    is_haifeng,
                )?;
                Ok(json!({
                    "ok": true,
                    "path": dest.to_string_lossy(),
                    "override_count": overrides.len(),
                }))
            }
            "power_adjust.export_decl" => {
                self.ensure_loaded(cfg);
                let company = canonical_station(params["company"].as_str().unwrap_or(""));
                let weather = params["weather"].as_str().unwrap_or("晴");
                let extra = params["extra"].as_f64().unwrap_or(0.0);
                let pv_night_fixed_one = params["pv_night_fixed_one"].as_bool().unwrap_or(true);
                let overrides = parse_overrides(params)?;
                let save_path_raw = params["save_path"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .ok_or("请指定申报表保存路径")?;

                let (recs, start, end, _, _, _, decl_path, _, _) = self.recommend_inner(
                    cfg,
                    &company,
                    params["start"].as_str(),
                    params["end"].as_str(),
                    weather,
                    extra,
                )?;
                let tpl_path = decl_path
                    .filter(|p| p.is_file())
                    .ok_or("请先绑定三站共用的申报表模板")?;

                let decl_info = parse_decl_file(&tpl_path)?;
                let is_haifeng = company == "海风";

                // Priority: overrides[h] > pv_night_fixed_one (for non-haifeng) > algorithm coef
                let mut coef_by_hour: BTreeMap<usize, f64> = BTreeMap::new();
                for r in &recs {
                    let h = r.hour;
                    if let Some(&ov) = overrides.get(&h) {
                        coef_by_hour.insert(h, ov);
                    } else if !is_haifeng && pv_night_fixed_one && (h <= 5 || h >= 19) {
                        coef_by_hour.insert(h, 1.0);
                    } else if let Some(c) = r.coef {
                        coef_by_hour.insert(h, calc::round4(Some(c)).unwrap_or(c));
                    }
                }
                for (&h, &ov) in &overrides {
                    coef_by_hour.insert(h, ov);
                }

                let missing = (0..24)
                    .filter(|h| {
                        !coef_by_hour
                            .get(h)
                            .is_some_and(|v| v.is_finite() && *v > 0.0)
                    })
                    .map(|h| format!("{h:02}:00"))
                    .collect::<Vec<_>>();
                if !missing.is_empty() {
                    return Err(format!(
                        "无法导出申报表，以下时段缺少有效系数：{}。请补抓或人工微调。",
                        missing.join("、")
                    ));
                }
                if let Some(warning) =
                    declaration_warning(&self.price[&company], &company, start.as_deref(), &end)?
                {
                    if params["confirmed_gaps"].as_str() != Some(warning.as_str()) {
                        return Ok(json!({"ok": false, "confirmation_required": warning}));
                    }
                }

                let mut dest = service_config::expand(save_path_raw);
                let tpl_ext = tpl_path
                    .extension()
                    .and_then(|e| e.to_str())
                    .unwrap_or("xls")
                    .to_ascii_lowercase();
                let dest_ext = dest
                    .extension()
                    .and_then(|e| e.to_str())
                    .unwrap_or("")
                    .to_ascii_lowercase();
                // Retain explicit legacy RPC requests for BIFF8 clients only.
                let legacy = tpl_ext == "xls" && dest_ext == "xls";
                if !legacy && dest_ext != "xlsx" {
                    dest = dest.with_extension("xlsx");
                }
                if dest.exists() && fs::canonicalize(&dest).ok() == fs::canonicalize(&tpl_path).ok() {
                    return Err("请另选保存位置，不能覆盖申报表模板".into());
                }

                let fname_for_date = params["filename"]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
                    .map(String::from)
                    .unwrap_or_else(|| {
                        dest.file_name()
                            .unwrap_or_default()
                            .to_string_lossy()
                            .into_owned()
                    });
                let a1_date = parse_name_date(&fname_for_date).unwrap_or_else(|| {
                    Local::now()
                        .date_naive()
                        .checked_add_days(Days::new(2))
                        .unwrap_or_else(|| Local::now().date_naive())
                });
                let coef_col: u16 = if decl_info.layout == "haifeng" { 13 } else { 10 };

                if legacy {
                    let src_bytes =
                        fs::read(&tpl_path).map_err(|e| format!("读取申报模板失败：{e}"))?;
                    let orig_formulas = xls_patch::count_formulas(&src_bytes)?;
                    let epoch = NaiveDate::from_ymd_opt(1899, 12, 30).unwrap();
                    let serial = (a1_date - epoch).num_days() as f64;

                    let mut updates: HashMap<(u16, u16), f64> = HashMap::new();
                    updates.insert((0, 0), serial);
                    for (&h, &val) in &coef_by_hour {
                        updates.insert(((h + 1) as u16, coef_col - 1), val);
                    }
                    let patched = xls_patch::patch_xls(&src_bytes, &updates)?;
                    atomic_write_bytes(&dest, &patched)?;

                    let readback_bytes =
                        fs::read(&dest).map_err(|e| format!("写后回读申报表失败：{e}"))?;
                    let new_formulas = xls_patch::count_formulas(&readback_bytes)?;
                    if new_formulas != orig_formulas {
                        return Err(format!(
                            "写后回读校验失败：公式数量不一致（原 {orig_formulas}，现 {new_formulas}）"
                        ));
                    }
                    let check_coords: Vec<(u16, u16)> = updates.keys().copied().collect();
                    let read_vals = xls_patch::read_cells(&readback_bytes, &check_coords)?;
                    for (coord, expected) in &updates {
                        let actual = read_vals.get(coord).copied().ok_or_else(|| {
                            format!(
                                "写后回读未找到单元格 {}",
                                xls_patch::cell_addr(coord.0, coord.1)
                            )
                        })?;
                        if !actual.is_finite() || (actual - expected).abs() > 1e-4 {
                            return Err(format!(
                                "写后回读校验失败：单元格 {} 期望 {}，实读 {}",
                                xls_patch::cell_addr(coord.0, coord.1),
                                expected,
                                actual
                            ));
                        }
                    }

                    Ok(json!({
                        "ok": true,
                        "path": dest.to_string_lossy(),
                        "verified": true,
                        "formula_count": new_formulas,
                        "patched_cells": updates.len(),
                        "override_count": overrides.len(),
                        "layout": decl_info.layout,
                        "a1_date": a1_date.to_string(),
                    }))
                } else {
                    let coef_map: Map<String, Value> = coef_by_hour
                        .into_iter()
                        .map(|(h, v)| (h.to_string(), json!(v)))
                        .collect();
                    run_export_templates_py(
                        cfg,
                        &json!({
                            "action": "fill_xlsx_decl",
                            "station": company,
                            "src_path": tpl_path.to_string_lossy(),
                            "coef_by_hour": coef_map,
                            "save_path": dest.to_string_lossy(),
                            "a1_date": a1_date.to_string(),
                            "coef_col": coef_col,
                        }),
                    )
                }
            }
            "power_adjust.save_params" => {
                self.ensure_loaded(cfg);
                if let Some(v) = params.get("sensitivity").and_then(Value::as_f64) {
                    if !v.is_finite() || v < 0.0 {
                        return Err("概率灵敏度必须为非负有限数值".into());
                    }
                    self.config.sensitivity = v;
                }
                let next_min = params
                    .get("coef_min")
                    .and_then(Value::as_f64)
                    .unwrap_or(self.config.coef_min);
                let next_max = params
                    .get("coef_max")
                    .and_then(Value::as_f64)
                    .unwrap_or(self.config.coef_max);
                if !next_min.is_finite() || !next_max.is_finite() || next_min >= next_max {
                    return Err("系数下限必须小于系数上限".into());
                }
                self.config.coef_min = next_min;
                self.config.coef_max = next_max;

                if let Some(wt) = params.get("weather_table").and_then(Value::as_object) {
                    let mut map = BTreeMap::new();
                    for (k, v) in wt {
                        let name = k.trim();
                        if name.is_empty() {
                            continue;
                        }
                        let num = v.as_f64().unwrap_or(0.0);
                        if num.is_finite() {
                            map.insert(name.to_string(), num);
                        }
                    }
                    if !map.is_empty() {
                        self.config.weather_table = map;
                    }
                }

                if let Some(pt) = params.get("prob_tiers").and_then(Value::as_object) {
                    let parse_side = |arr: Option<&Value>| -> Vec<ProbTier> {
                        let mut tiers: Vec<ProbTier> = arr
                            .and_then(Value::as_array)
                            .into_iter()
                            .flatten()
                            .filter_map(|v| {
                                let mn = v.get("min")?.as_f64()?;
                                let c = v.get("coef")?.as_f64()?;
                                (mn.is_finite() && c.is_finite())
                                    .then_some(ProbTier { min: mn, coef: c })
                            })
                            .collect();
                        tiers.sort_by(|a, b| {
                            b.min
                                .partial_cmp(&a.min)
                                .unwrap_or(std::cmp::Ordering::Equal)
                        });
                        let mut deduped: Vec<ProbTier> = Vec::new();
                        for t in tiers {
                            if !deduped.iter().any(|x| {
                                (x.min - t.min).abs() < 1e-9 && (x.coef - t.coef).abs() < 1e-9
                            }) {
                                deduped.push(t);
                            }
                        }
                        deduped
                    };
                    self.config.prob_tiers = ProbTiers {
                        high: parse_side(pt.get("high")),
                        low: parse_side(pt.get("low")),
                    };
                }

                if let Some(fc) = params.get("fetch").and_then(Value::as_object) {
                    let enabled = fc
                        .get("enabled")
                        .and_then(Value::as_bool)
                        .unwrap_or(self.config.fetch.enabled);
                    let stations: Vec<String> = fc
                        .get("stations")
                        .and_then(Value::as_array)
                        .map(|arr| {
                            let mut out = Vec::new();
                            for v in arr {
                                if let Some(s) = v.as_str() {
                                    let canon = canonical_station(s);
                                    if matches!(canon.as_str(), "归湖" | "鮀莲" | "海风")
                                        && !out.contains(&canon)
                                    {
                                        out.push(canon);
                                    }
                                }
                            }
                            out
                        })
                        .filter(|v| !v.is_empty())
                        .unwrap_or_else(|| self.config.fetch.stations.clone());
                    self.config.fetch = FetchConfig { enabled, stations };
                }

                save_config_to_disk(cfg, &self.config)?;
                Ok(json!({"ok": true, "state": self.state_json(cfg)}))
            }
            "power_adjust.reset_defaults" => {
                self.ensure_loaded(cfg);
                self.config.sensitivity = 1.0;
                self.config.coef_min = 0.6;
                self.config.coef_max = 1.4;
                self.config.weather_table = default_weather_table();
                self.config.prob_tiers = default_prob_tiers();
                save_config_to_disk(cfg, &self.config)?;
                Ok(json!({"ok": true, "state": self.state_json(cfg)}))
            }
            _ => Err(format!("不支持的功率调整助手操作：{method}")),
        }
    }
}
